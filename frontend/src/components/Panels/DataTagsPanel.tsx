import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  IconButton,
  InputLabel,
  List,
  ListItem,
  ListItemText,
  MenuItem,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import { dataTagsApi, tableAttributesApi } from "../../api/client";
import { useAllModelTables, useDataTags, useModelPolicyAccess, useTargetAvailability, useSources } from "../../api/hooks";
import { useConfirm } from "../Confirm";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";
import type {
  DataTag,
  DataTagCreate,
  DataTagUpdate,
  TableAttribute,
} from "../../api/types";

interface TagFormState {
  tag_name: string;
  description: string;
  // F-008-08: column assignment — the whole point of a data tag.
  columnIds: string[];
  // column_id -> "table.column" labels for the assigned-column chips.
  columnLabels: Record<string, string>;
}

const EMPTY_FORM: TagFormState = {
  tag_name: "",
  description: "",
  columnIds: [],
  columnLabels: {},
};

export default function DataTagsPanel({ readOnly }: { readOnly: boolean }) {
  const t = useT();
  const { projectId, modelId } = useParams();
  const canRead = useModelPolicyAccess(projectId!, modelId!);
  if (canRead === undefined) return <CircularProgress size={24} />;
  if (!canRead) {
    return <Alert severity="info">{t("dataTags.accessRestricted")}</Alert>;
  }
  return <DataTagsContent readOnly={readOnly} />;
}

function DataTagsContent({ readOnly }: { readOnly: boolean }) {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId!, modelId!);
  const confirm = useConfirm();
  const t = useT();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editId, setEditId] = useState<string | null>(null);
  const [form, setForm] = useState<TagFormState>(EMPTY_FORM);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  // F-008-17: surface list-level mutation errors (e.g. a failed delete) that
  // happen while the dialog is closed.
  const [panelError, setPanelError] = useState<string | null>(null);
  const [pickerTableId, setPickerTableId] = useState<string>("");

  const tags = useDataTags(projectId!, modelId!);
  const sources = useSources(projectId!, modelId!);
  const sourceIds = useMemo(
    () => (sources.data ?? []).map((s) => s.id),
    [sources.data],
  );
  const allTables = useAllModelTables(projectId!, modelId!, sourceIds);

  const pickerColumns = useQuery({
    queryKey: ["tableAttributes", projectId, modelId, pickerTableId],
    queryFn: () => tableAttributesApi.list(projectId!, modelId!, pickerTableId),
    enabled: !readOnly && !!projectId && !!modelId && !!pickerTableId && dialogOpen,
  });

  const pickerTable = (allTables.data ?? []).find((tb) => tb.id === pickerTableId);
  const pickerTableLabel = pickerTable
    ? pickerTable.alias || pickerTable.physical_name
    : "";

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["data-tags", projectId, modelId] });
  };

  const createMut = useMutation({
    mutationFn: (data: DataTagCreate) => {
      data.column_ids?.forEach((id) => availability.assertAvailable("column", id));
      return dataTagsApi.create(projectId!, modelId!, data);
    },
    onSuccess: () => {
      invalidate();
      setDialogOpen(false);
      setFormError(null);
    },
    onError: (e: unknown) =>
      setFormError(
        t("dataTags.saveFailed", { error: extractApiError(e, "") || t("errors.requestFailed") }),
      ),
  });

  const updateMut = useMutation({
    mutationFn: async ({ id, data }: { id: string; data: DataTagUpdate }) => {
      const contextKey = availability.contextKey;
      const prior = tags.data?.find((tag) => tag.id === id);
      if (!prior && availability.scoped) availability.assertAvailable("column", undefined);
      [...(prior?.columns.map((column) => column.column_id) ?? []), ...(data.column_ids ?? [])]
        .forEach((id) => availability.assertAvailable("column", id));
      try {
        return await dataTagsApi.update(projectId!, modelId!, id, data);
      } catch (err) {
        if (!isAxiosError(err) || err.response?.status !== 409) throw err;
        const detail = err.response.data?.detail;
        if (detail?.error_code !== "DATA_TAG_CLS_RESTRICTION_DEPENDENTS") throw err;
        const accepted = await confirm({
          title: t("dataTags.confirmProtectedRemovalTitle"),
          message: t("dataTags.confirmProtectedRemovalMessage", {
            personas: detail.dependent_personas.join(", "),
          }),
          confirmLabel: t("common.save"),
        });
        if (!accepted) return null;
        availability.assertCurrent(contextKey);
        return dataTagsApi.update(projectId!, modelId!, id, data, true);
      }
    },
    onSuccess: (updated) => {
      if (updated === null) return;
      invalidate();
      setDialogOpen(false);
      setFormError(null);
    },
    onError: (e: unknown) =>
      setFormError(
        t("dataTags.saveFailed", { error: extractApiError(e, "") || t("errors.requestFailed") }),
      ),
  });

  const deleteMut = useMutation({
    mutationFn: (id: string) => {
      const tag = tags.data?.find((item) => item.id === id);
      if (!tag && availability.scoped) availability.assertAvailable("column", undefined);
      tag?.columns.forEach((column) => availability.assertAvailable("column", column.column_id));
      return dataTagsApi.delete(projectId!, modelId!, id);
    },
    onSuccess: () => {
      invalidate();
      setPanelError(null);
    },
    // F-008-17: a delete failure must surface, not vanish silently.
    onError: (e: unknown) =>
      setPanelError(
        t("dataTags.saveFailed", { error: extractApiError(e, "") || t("errors.requestFailed") }),
      ),
  });

  const openCreate = () => {
    setEditId(null);
    setForm(EMPTY_FORM);
    setFormError(null);
    setPickerTableId("");
    setDialogOpen(true);
  };

  const openEdit = (tag: DataTag) => {
    if (!tag.columns.every((column) => availability.allows("column", column.column_id))) return;
    setEditId(tag.id);
    const labels: Record<string, string> = {};
    for (const c of tag.columns) {
      labels[c.column_id] = `${c.table_name}.${c.column_name}`;
    }
    setForm({
      tag_name: tag.tag_name,
      description: tag.description || "",
      columnIds: tag.columns.map((c) => c.column_id),
      columnLabels: labels,
    });
    setFormError(null);
    setPickerTableId("");
    setDialogOpen(true);
  };

  const toggleColumn = (attr: TableAttribute) => {
    if (!availability.allows("column", attr.id)) return;
    setForm((prev) => {
      const present = prev.columnIds.includes(attr.id);
      const columnIds = present
        ? prev.columnIds.filter((id) => id !== attr.id)
        : [...prev.columnIds, attr.id];
      const columnLabels = { ...prev.columnLabels };
      if (present) {
        delete columnLabels[attr.id];
      } else {
        columnLabels[attr.id] = `${pickerTableLabel}.${attr.name}`;
      }
      return { ...prev, columnIds, columnLabels };
    });
  };

  const removeColumn = (columnId: string) => {
    if (!availability.allows("column", columnId)) return;
    setForm((prev) => {
      const columnLabels = { ...prev.columnLabels };
      delete columnLabels[columnId];
      return {
        ...prev,
        columnIds: prev.columnIds.filter((id) => id !== columnId),
        columnLabels,
      };
    });
  };

  const handleSave = async () => {
    const contextKey = availability.contextKey;
    const payload = {
      tag_name: form.tag_name,
      description: form.description || null,
      column_ids: form.columnIds,
    };
    if (editId) {
      const prior = tags.data?.find((tag) => tag.id === editId);
      if (prior?.columns.length && payload.column_ids.length === 0) {
        const accepted = await confirm({
          title: t("dataTags.clearColumnsTitle"),
          message: t("dataTags.clearColumnsMessage"),
          confirmLabel: t("common.save"),
        });
        if (!accepted) return;
      }
      try { availability.assertCurrent(contextKey); }
      catch (err) { setFormError(extractApiError(err, t("workingTarget.changed"))); return; }
      updateMut.mutate({ id: editId, data: payload });
    } else {
      createMut.mutate(payload as DataTagCreate);
    }
  };

  const handleDelete = async (tag: DataTag) => {
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("dataTags.deleteConfirmTitle", { name: tag.tag_name }),
      message: t("dataTags.deleteMessage"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteMut.mutate(tag.id); }
      catch (err) { setPanelError(err instanceof Error ? err.message : t("workingTarget.changed")); }
    }
  };

  const totalColumns = tags.data
    ? tags.data.reduce((s, t) => s + t.columns.length, 0)
    : 0;

  if (tags.isError) {
    const forbidden = isAxiosError(tags.error) && tags.error.response?.status === 403;
    return (
      <Alert
        severity={forbidden ? "info" : "error"}
        action={!forbidden && <Button color="inherit" onClick={() => void tags.refetch()}>{t("common.retry")}</Button>}
      >
        {t(forbidden ? "dataTags.accessRestricted" : "dataTags.loadFailed")}
      </Alert>
    );
  }

  return (
    <Box sx={{ p: 2 }}>
      <Typography variant="h6" gutterBottom>
        {t("dataTags.title")}
      </Typography>

      {panelError && (
        <Alert severity="error" sx={{ mb: 2 }} onClose={() => setPanelError(null)}>
          {panelError}
        </Alert>
      )}

      {tags.data && tags.data.length > 0 && (
        <Alert severity="info" sx={{ mb: 2 }}>
          {t("dataTags.summary", {
            tags: t("dataTags.appliedTags", { count: tags.data.length }),
            columns: t("dataTags.columnCount", { count: totalColumns }),
          })}
        </Alert>
      )}

      {!readOnly && <Stack direction="row" justifyContent="flex-end" sx={{ mb: 1 }}>
        <Button
          startIcon={<AddIcon />}
          variant="contained"
          size="small"
          onClick={openCreate}
        >
          {t("dataTags.addButton")}
        </Button>
      </Stack>}

      {tags.isLoading && <CircularProgress size={24} />}

      {tags.data && tags.data.length === 0 && (
        <Typography color="text.secondary" sx={{ py: 2 }}>
          {t("dataTags.noTags")}
        </Typography>
      )}

      {tags.data &&
        tags.data.map((tag) => (
          <Box
            key={tag.id}
            aria-disabled={!tag.columns.every((column) => availability.allows("column", column.column_id))}
            title={tag.columns.some((column) => !availability.allows("column", column.column_id)) ? t("workingTarget.unavailable") : ""}
            sx={{
              filter: tag.columns.every((column) => availability.allows("column", column.column_id)) ? undefined : "grayscale(1)", opacity: tag.columns.every((column) => availability.allows("column", column.column_id)) ? 1 : 0.45,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              mb: 1,
              px: 2,
              py: 1,
            }}
          >
            <Box display="flex" alignItems="center">
              <IconButton
                size="small"
                aria-label={tag.tag_name}
                aria-expanded={expanded === tag.id}
                onClick={() =>
                  setExpanded(expanded === tag.id ? null : tag.id)
                }
              >
                {expanded === tag.id ? (
                  <ExpandLessIcon fontSize="small" />
                ) : (
                  <ExpandMoreIcon fontSize="small" />
                )}
              </IconButton>
              <Typography fontWeight={600} sx={{ flexGrow: 1, ml: 1 }}>
                {tag.tag_name}
              </Typography>
              <Chip
                label={t("dataTags.columnCount", { count: tag.columns.length })}
                size="small"
                sx={{ mr: 1 }}
              />
              {!readOnly && <Tooltip title={t("common.edit")}>
                <IconButton size="small" disabled={!tag.columns.every((column) => availability.allows("column", column.column_id))} onClick={() => openEdit(tag)}>
                  <EditIcon fontSize="small" />
                </IconButton>
              </Tooltip>}
              {!readOnly && <Tooltip title={t("common.delete")}>
                <IconButton size="small" disabled={!tag.columns.every((column) => availability.allows("column", column.column_id))} onClick={() => handleDelete(tag)}>
                  <DeleteIcon fontSize="small" />
                </IconButton>
              </Tooltip>}
            </Box>
            {tag.description && (
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ ml: 5 }}
              >
                <bdi>{tag.description}</bdi>
              </Typography>
            )}
            <Collapse in={expanded === tag.id}>
              {tag.columns.length === 0 ? (
                <Typography
                  variant="body2"
                  color="text.secondary"
                  sx={{ ml: 5, mt: 1 }}
                >
                  {t("dataTags.noColumnsAssigned")}
                </Typography>
              ) : (
                <List dense sx={{ ml: 4 }}>
                  {tag.columns.map((c) => (
                    <ListItem key={c.column_id} disablePadding>
                      <ListItemText
                        primary={`${c.table_name}.${c.column_name}`}
                        primaryTypographyProps={{ variant: "body2" }}
                      />
                    </ListItem>
                  ))}
                </List>
              )}
            </Collapse>
          </Box>
        ))}

      <Dialog
        open={!readOnly && dialogOpen}
        onClose={() => setDialogOpen(false)}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>
          {editId ? t("dataTags.editDialogTitle") : t("dataTags.createDialogTitle")}
        </DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ mt: 1 }}>
            {formError && (
              <Alert severity="error" onClose={() => setFormError(null)}>
                {formError}
              </Alert>
            )}
            <TextField
              label={t("dataTags.tagNameLabel")}
              size="small"
              fullWidth
              required
              value={form.tag_name}
              onChange={(e) => setForm({ ...form, tag_name: e.target.value })}
              placeholder={t("dataTags.tagNamePlaceholder")}
            />
            <TextField
              label={t("dataTags.descriptionLabel")}
              size="small"
              fullWidth
              multiline
              rows={2}
              value={form.description}
              onChange={(e) =>
                setForm({ ...form, description: e.target.value })
              }
              placeholder={t("dataTags.descriptionPlaceholder")}
            />

            {/* F-008-08: column picker — assign the columns this tag covers. */}
            <Box>
              <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
                {t("dataTags.columnsSectionTitle")}
              </Typography>
              <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
                {t("dataTags.columnsSectionDescription")}
              </Typography>

              {form.columnIds.length > 0 && (
                <Stack
                  direction="row"
                  spacing={0.5}
                  flexWrap="wrap"
                  useFlexGap
                  sx={{ mb: 1 }}
                >
                  {form.columnIds.map((id) => (
                    <Chip
                      key={id}
                      label={form.columnLabels[id] ?? id}
                      size="small"
                      disabled={!availability.allows("column", id)}
                      onDelete={() => removeColumn(id)}
                    />
                  ))}
                </Stack>
              )}

              <FormControl size="small" fullWidth sx={{ mb: 1 }}>
                <InputLabel id="data-tag-table-picker-label">
                  {t("dataTags.selectTableLabel")}
                </InputLabel>
                <Select
                  labelId="data-tag-table-picker-label"
                  value={pickerTableId}
                  label={t("dataTags.selectTableLabel")}
                  onChange={(e) => setPickerTableId(String(e.target.value))}
                >
                  {(allTables.data ?? []).map((tb) => (
                    <MenuItem key={tb.id} value={tb.id} disabled={!availability.allows("table", tb.id, true)}>
                      {tb.alias || tb.physical_name}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>

              {pickerTableId && pickerColumns.isLoading && (
                <CircularProgress size={18} />
              )}
              {pickerTableId && pickerColumns.data && (
                <Box
                  sx={{
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    maxHeight: 180,
                    overflowY: "auto",
                    px: 1.5,
                    py: 1,
                  }}
                >
                  {pickerColumns.data.filter((a) => !a.is_user_defined).length === 0 ? (
                    <Typography variant="body2" color="text.secondary">
                      {t("dataTags.noColumnsInTable")}
                    </Typography>
                  ) : (
                    pickerColumns.data
                      .filter((a) => !a.is_user_defined)
                      .map((attr) => (
                        <Stack
                          key={attr.id}
                          direction="row"
                          alignItems="center"
                          spacing={1}
                          sx={{ mb: 0.25 }}
                        >
                          <input
                            type="checkbox"
                            id={`tag-col-${attr.id}`}
                            checked={form.columnIds.includes(attr.id)}
                            disabled={!availability.allows("column", attr.id)}
                            onChange={() => toggleColumn(attr)}
                          />
                          <label htmlFor={`tag-col-${attr.id}`}>
                            <Typography variant="body2">
                              {attr.name}
                              <Typography
                                component="span"
                                variant="caption"
                                color="text.secondary"
                              >
                                {" "}
                                {attr.data_type}
                              </Typography>
                            </Typography>
                          </label>
                        </Stack>
                      ))
                  )}
                </Box>
              )}
            </Box>
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={
              form.columnIds.some((id) => !availability.allows("column", id)) ||
              !form.tag_name || createMut.isPending || updateMut.isPending
            }
          >
            {editId ? t("dataTags.updateButton") : t("dataTags.createButton")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}

