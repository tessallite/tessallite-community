import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";

import { conformedDimensionsApi } from "../../api/client";
import {
  useConformedDimensions,
  useDimensions, useTargetAvailability,
  useFactGroups,
} from "../../api/hooks";
import type {
  ConformedDimension,
  ConformedDimensionCreate,
  ConformedDimensionUpdate,
  FactGroupDimensionBindingCreate,
} from "../../api/types";
import { useBuilderStore } from "../../store/builderStore";
import { useConfirm } from "../Confirm";
import { extractApiError } from "../../utils/extractApiError";
import { useT } from "../../i18n";
import MapSharedDimensionDialog from "./MapSharedDimensionDialog";

interface BindingForm {
  factGroupId: string;
  dimensionId: string;
}

interface FormState {
  name: string;
  displayName: string;
  bindings: BindingForm[];
}

const EMPTY_BINDING: BindingForm = { factGroupId: "", dimensionId: "" };

const EMPTY: FormState = {
  name: "",
  displayName: "",
  bindings: [{ ...EMPTY_BINDING }],
};

function toForm(identity: ConformedDimension): FormState {
  return {
    name: identity.name,
    displayName: identity.display_name ?? "",
    bindings: identity.bindings.map((binding) => ({
      factGroupId: binding.fact_group_id,
      dimensionId: binding.dimension_id,
    })),
  };
}

/** Another model's shared dimension is shown as model.name (project.model.object). */
function qualifiedConformedName(identity: ConformedDimension, modelId: string, label: string): string {
  return identity.owner_model_slug && identity.owner_model_id !== modelId
    ? `${identity.owner_model_slug}.${label}`
    : label;
}

export default function ConformedDimensionsPanel() {
  const { projectId = "", modelId = "" } = useParams();
  const t = useT();
  const readOnly = useBuilderStore((state) => state.readOnly);
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const confirm = useConfirm();
  const identities = useConformedDimensions(projectId, modelId);
  const groups = useFactGroups(projectId, modelId);
  const dimensions = useDimensions(projectId, readOnly ? "" : modelId);
  const queryKey = ["conformedDimensions", projectId, modelId];
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY);
  const [error, setError] = useState<string | null>(null);
  const [mapping, setMapping] = useState<ConformedDimension | null>(null);
  const bindingOptions = useQuery({
    queryKey: ["conformedBindingOptions", projectId, modelId],
    queryFn: ({ signal }) => conformedDimensionsApi.bindingOptions(projectId, modelId, signal),
    enabled: !readOnly && (dialogOpen || Boolean(mapping)),
    staleTime: 0,
  });
  const canBind = (binding: BindingForm) =>
    bindingOptions.data?.[binding.factGroupId]?.includes(binding.dimensionId) ?? false;
  const boundHere = (identities.data ?? []).filter((identity) => identity.bindings.length > 0);
  const elsewhere = (identities.data ?? []).filter((identity) => identity.bindings.length === 0);

  const groupOptions = useMemo(
    () => [...(groups.data ?? [])].sort((a, b) => a.name.localeCompare(b.name)),
    [groups.data],
  );
  const dimensionOptions = useMemo(
    () =>
      [...(dimensions.data ?? [])]
        .filter((dimension) => Boolean(dimension.source_column_id))
        .sort((a, b) =>
          (a.display_name || a.name).localeCompare(b.display_name || b.name),
        ),
    [dimensions.data],
  );

  const buildBindings = (): FactGroupDimensionBindingCreate[] =>
    form.bindings.map((binding) => {
      if (!canBind(binding)) {
        throw new Error(t("conformed.physicalKeyRequired"));
      }
      availability.assertAvailable("dimension", binding.dimensionId);
      return { fact_group_id: binding.factGroupId, dimension_id: binding.dimensionId };
    });

  const saveMut = useMutation({
    mutationFn: () => {
      if (editingId) {
        const prior = identities.data?.find((identity) => identity.id === editingId);
        if (!prior && availability.scoped) availability.assertAvailable("dimension", undefined);
        prior?.bindings.forEach((binding) => availability.assertAvailable("dimension", binding.dimension_id));
      }
      const bindings = buildBindings();
      const data: ConformedDimensionCreate | ConformedDimensionUpdate = {
        name: form.name.trim(),
        display_name: form.displayName.trim() || form.name.trim(),
        bindings,
      };
      return editingId
        ? conformedDimensionsApi.update(projectId, modelId, editingId, data)
        : conformedDimensionsApi.create(projectId, modelId, data as ConformedDimensionCreate);
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey });
      setDialogOpen(false);
      setError(null);
    },
    onError: (cause) =>
      setError(extractApiError(cause, t("conformed.saveError"))),
  });

  const deleteMut = useMutation({
    mutationFn: (identityId: string) => {
      const identity = identities.data?.find((item) => item.id === identityId);
      if (!identity && availability.scoped) availability.assertAvailable("dimension", undefined);
      identity?.bindings.forEach((binding) => availability.assertAvailable("dimension", binding.dimension_id));
      return conformedDimensionsApi.delete(projectId, modelId, identityId);
    },
    onSuccess: () => qc.invalidateQueries({ queryKey }),
    onError: (cause) =>
      setError(extractApiError(cause, t("conformed.deleteError"))),
  });

  function openCreate() {
    setForm({ ...EMPTY, bindings: [{ ...EMPTY_BINDING }] });
    setEditingId(null);
    setError(null);
    setDialogOpen(true);
  }

  function openEdit(identity: ConformedDimension) {
    setForm(toForm(identity));
    setEditingId(identity.id);
    setError(null);
    setDialogOpen(true);
  }

  function updateBinding(index: number, next: Partial<BindingForm>) {
    setForm((current) => ({
      ...current,
      bindings: current.bindings.map((binding, itemIndex) =>
        itemIndex === index ? { ...binding, ...next } : binding,
      ),
    }));
  }

  async function handleDelete(identity: ConformedDimension) {
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("conformed.deleteTitle"),
      message: t("conformed.deleteMessage", { name: identity.name }),
      confirmLabel: t("common.delete"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteMut.mutate(identity.id); }
      catch (err) { setError(err instanceof Error ? err.message : t("workingTarget.changed")); }
    }
  }

  const isLoading = identities.isLoading || groups.isLoading || dimensions.isLoading;
  const canSave = Boolean(
    form.name.trim() && form.bindings.length > 0
      && form.bindings.every(canBind),
  );

  return (
    <Box sx={{ p: 2, overflow: "auto" }}>
      <Box display="flex" alignItems="center" justifyContent="space-between" mb={1}>
        <Typography variant="subtitle1" fontWeight={700}>{t("conformed.title")}</Typography>
        {!readOnly && (
          <Button size="small" startIcon={<AddIcon />} variant="contained" onClick={openCreate}>
            {t("conformed.add")}
          </Button>
        )}
      </Box>
      <Typography variant="body2" color="text.secondary" mb={2}>
        {t("conformed.description")}
      </Typography>
      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
      {isLoading && <CircularProgress size={20} />}
      {identities.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {extractApiError(identities.error, t("conformed.loadError"))}
        </Alert>
      )}
      {!isLoading && !identities.isError && boundHere.length === 0 && (
        <Typography variant="body2" color="text.secondary">{t("conformed.none")}</Typography>
      )}
      <Stack spacing={1.5}>
        {boundHere.map((identity) => (
          <Card key={identity.id} variant="outlined" aria-disabled={!identity.bindings.every((binding) => availability.allows("dimension", binding.dimension_id))}
            title={identity.bindings.some((binding) => !availability.allows("dimension", binding.dimension_id)) ? t("workingTarget.unavailable") : ""}
            sx={{ filter: identity.bindings.every((binding) => availability.allows("dimension", binding.dimension_id)) ? undefined : "grayscale(1)", opacity: identity.bindings.every((binding) => availability.allows("dimension", binding.dimension_id)) ? 1 : 0.45 }}>
            <CardContent sx={{ py: 1.5, "&:last-child": { pb: 1.5 } }}>
              <Box display="flex" alignItems="center" justifyContent="space-between">
                <Box>
                  <Typography variant="subtitle2">{qualifiedConformedName(identity, modelId, identity.name)}</Typography>
                  <Typography variant="caption" color="text.secondary" fontFamily="monospace">
                    {t("conformed.bindingCount", { count: identity.bindings.length })}
                  </Typography>
                </Box>
                {!readOnly && (
                  <Box display="flex" gap={0.5}>
                    <IconButton size="small" disabled={!identity.bindings.every((binding) => availability.allows("dimension", binding.dimension_id))} onClick={() => openEdit(identity)} aria-label={t("conformed.edit")}><EditIcon fontSize="small" /></IconButton>
                    <IconButton size="small" color="error" disabled={!identity.bindings.every((binding) => availability.allows("dimension", binding.dimension_id))} onClick={() => handleDelete(identity)} aria-label={t("conformed.deleteAria")}><DeleteIcon fontSize="small" /></IconButton>
                  </Box>
                )}
              </Box>
              {identity.bindings.map((binding) => (
                <Typography key={binding.id} variant="caption" color="text.secondary" display="block">
                  {binding.fact_group_name ?? binding.fact_group_id} → {binding.dimension_name ?? binding.dimension_id}
                </Typography>
              ))}
            </CardContent>
          </Card>
        ))}
      </Stack>

      {elsewhere.length > 0 && (
        <Box mt={3}>
          <Typography variant="subtitle2">{t("conformed.elsewhereTitle")}</Typography>
          <Typography variant="body2" color="text.secondary" mb={1}>{t("conformed.elsewhereHelp")}</Typography>
          <Stack spacing={1}>
            {elsewhere.map((identity) => (
              <Box key={identity.id} display="flex" alignItems="center" justifyContent="space-between">
                <Typography variant="body2">{qualifiedConformedName(identity, modelId, identity.display_name || identity.name)}</Typography>
                {!readOnly && (
                  <Button size="small" onClick={() => setMapping(identity)}>{t("conformed.mapHere")}</Button>
                )}
              </Box>
            ))}
          </Stack>
        </Box>
      )}

      <MapSharedDimensionDialog
        projectId={projectId}
        modelId={modelId}
        identity={mapping}
        groups={groupOptions}
        bindingOptions={bindingOptions.data}
        bindingOptionsError={bindingOptions.isError}
        allowsDimension={(id) => availability.allows("dimension", id)}
        onClose={() => setMapping(null)}
      />

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{editingId ? t("conformed.edit") : t("conformed.create")}</DialogTitle>
        <DialogContent>
          {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}
          {bindingOptions.isError && <Alert severity="error">{t("conformed.bindingOptionsError")}</Alert>}
          <TextField label={t("conformed.name")} fullWidth margin="normal" value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} autoFocus />
          <TextField label={t("conformed.displayName")} fullWidth margin="normal" value={form.displayName} onChange={(event) => setForm({ ...form, displayName: event.target.value })} />
          <Typography variant="subtitle2" sx={{ mt: 2, mb: 1 }}>{t("conformed.bindings")}</Typography>
          <Stack spacing={2}>
            {form.bindings.map((binding, index) => {
              const options = dimensionOptions.filter((dimension) =>
                bindingOptions.data?.[binding.factGroupId]?.includes(dimension.id),
              );
              const selectedDimension = options.find((dimension) => dimension.id === binding.dimensionId);
              return (
                <Box key={`${index}-${binding.factGroupId}`} sx={{ p: 1.5, border: 1, borderColor: "divider", borderRadius: 1 }}>
                  <Box display="flex" justifyContent="space-between" alignItems="center">
                    <Typography variant="caption">{t("conformed.binding", { index: index + 1 })}</Typography>
                    {form.bindings.length > 1 && <IconButton size="small" disabled={!availability.allows("dimension", binding.dimensionId)} onClick={() => setForm({ ...form, bindings: form.bindings.filter((_, itemIndex) => itemIndex !== index) })} aria-label={t("conformed.removeBinding")}><DeleteIcon fontSize="small" /></IconButton>}
                  </Box>
                  <FormControl fullWidth margin="dense">
                    <InputLabel>{t("conformed.factGroup")}</InputLabel>
                    <Select inputProps={{ "aria-label": t("conformed.factGroup") }} value={binding.factGroupId} label={t("conformed.factGroup")} onChange={(event) => updateBinding(index, { factGroupId: event.target.value, dimensionId: "" })}>
                      {groupOptions.map((group) => <MenuItem key={group.id} value={group.id}>{group.name}</MenuItem>)}
                    </Select>
                  </FormControl>
                  <FormControl fullWidth margin="dense">
                    <InputLabel>{t("conformed.dimensionKey")}</InputLabel>
                    <Select inputProps={{ "aria-label": t("conformed.dimensionKey") }} value={selectedDimension?.id ?? ""} disabled={!binding.factGroupId || bindingOptions.isPending} label={t("conformed.dimensionKey")} onChange={(event) => updateBinding(index, { dimensionId: event.target.value })}>
                      {options.map((dimension) => <MenuItem key={dimension.id} value={dimension.id} disabled={!availability.allows("dimension", dimension.id)}>{dimension.display_name || dimension.name} · {dimension.source_column_name}</MenuItem>)}
                    </Select>
                  </FormControl>
                  <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.5 }}>
                    {selectedDimension?.source_column_name
                      ? t("conformed.keyColumn", { name: selectedDimension.source_column_name })
                      : t("conformed.keyColumnUnset")}
                  </Typography>
                </Box>
              );
            })}
          </Stack>
          <Button size="small" startIcon={<AddIcon />} sx={{ mt: 1 }} onClick={() => setForm({ ...form, bindings: [...form.bindings, { ...EMPTY_BINDING }] })}>{t("conformed.addBinding")}</Button>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button variant="contained" disabled={!canSave || saveMut.isPending || form.bindings.some((binding) => !availability.allows("dimension", binding.dimensionId))} onClick={() => saveMut.mutate()}>{saveMut.isPending ? <CircularProgress size={16} /> : editingId ? t("common.save") : t("common.create")}</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
