import { Fragment, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  Stack,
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
import VisibilityIcon from "@mui/icons-material/Visibility";
import VisibilityOffIcon from "@mui/icons-material/VisibilityOff";
import { tableAttributesApi } from "../../../api/client";
import { useTableAttributes, useTargetAvailability } from "../../../api/hooks";
import type { ModelTable, TableAttribute } from "../../../api/types";
import SyncColumnsButton from "./SyncColumnsButton";
import { useT } from "../../../i18n";
import { extractApiError } from "../../../utils/extractApiError";

interface ColumnFields {
  display_name: string;
  description: string;
  is_hidden: boolean;
  is_primary_key: boolean;
}

function columnFields(col: TableAttribute): ColumnFields {
  return {
    display_name: col.display_name ?? "",
    description: col.description ?? "",
    is_hidden: col.is_hidden ?? false,
    is_primary_key: col.is_primary_key ?? false,
  };
}

interface Props {
  projectId: string;
  modelId: string;
  table: ModelTable;
  connectionId: string | null;
}

export default function ColumnsTab({ projectId, modelId, table, connectionId }: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const attributes = useTableAttributes(projectId, modelId, table.id);
  const [drafts, setDrafts] = useState<Record<string, Partial<ColumnFields>>>({});
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const physicalColumns = (attributes.data ?? []).filter((a) => !a.is_user_defined);
  const dirtyColumns = physicalColumns.filter((col) => Object.keys(drafts[col.id] ?? {}).length > 0);
  const hasUnavailableDraft = dirtyColumns.some((col) => !availability.allows("column", col.id));

  function patchDraft<K extends keyof ColumnFields>(col: TableAttribute, field: K, value: ColumnFields[K]) {
    if (saving || !availability.allows("column", col.id)) return;
    setDrafts((prev) => {
      const draft = { ...prev[col.id] };
      if (value === columnFields(col)[field]) delete draft[field];
      else draft[field] = value;
      return { ...prev, [col.id]: draft };
    });
  }

  async function saveAllDirty() {
    if (saving || hasUnavailableDraft || !dirtyColumns.length) return;
    setError(null);
    setSaving(true);
    const contextKey = availability.contextKey;
    const queryKey = ["tableAttributes", projectId, modelId, table.id];
    let savedAny = false;
    try {
      for (const { id } of dirtyColumns) {
        availability.assertCurrent(contextKey);
        availability.assertAvailable("column", id);
        const { display_name, description, ...flags } = drafts[id];
        const updated = await tableAttributesApi.updateColumn(projectId, modelId, table.id, id, {
          ...flags,
          ...(display_name === undefined ? {} : { display_name: display_name.trim() || null }),
          ...(description === undefined ? {} : { description: description.trim() || null }),
        });
        savedAny = true;
        qc.setQueryData<TableAttribute[]>([...queryKey, null], (rows) =>
          rows?.map((row) => row.id === id ? updated : row),
        );
        setDrafts((prev) => {
          const next = { ...prev };
          delete next[id];
          return next;
        });
      }
    } catch (err) {
      setError(extractApiError(err, t("columns.saveFailed")));
    } finally {
      if (savedAny) void qc.invalidateQueries({ queryKey });
      setSaving(false);
    }
  }

  return (
    <Box sx={{ pt: 1 }}>
      <Typography variant="caption" color="text.secondary" display="block" mb={1}>
        {t("columns.description")}
      </Typography>
      {error && (
        <Alert severity="error" sx={{ mb: 1 }} onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {attributes.isLoading ? (
        <Box display="flex" justifyContent="center" py={3}>
          <CircularProgress size={24} />
        </Box>
      ) : physicalColumns.length === 0 ? (
        <Box sx={{ py: 2, textAlign: "center" }}>
          <Typography variant="body2" color="text.secondary" mb={1}>
            {t("columns.noPhysicalColumns")}
          </Typography>
          <SyncColumnsButton
            projectId={projectId}
            modelId={modelId}
            table={table}
            connectionId={connectionId}
            variant="contained"
          />
          {!connectionId && (
            <Typography variant="caption" color="warning.main" display="block" mt={1}>
              {t("columns.noConnection")}
            </Typography>
          )}
        </Box>
      ) : (
        <Stack spacing={1.5}>
          <TableContainer
            sx={{ border: 1, borderColor: "divider", borderRadius: 1, maxHeight: 420 }}
          >
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50" }}>
                    {t("columns.columnHeader")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 80 }}>
                    {t("columns.typeHeader")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50" }}>
                    {t("columns.displayNameHeader")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 50, textAlign: "center" }}>
                    {t("columns.keyHeader")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 150, textAlign: "center" }}>
                    <Tooltip title={t("columns.hiddenHeaderHelp")}>
                      <span>{t("columns.hiddenHeader")}</span>
                    </Tooltip>
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {physicalColumns.map((col) => {
                  const draft = { ...columnFields(col), ...drafts[col.id] };
                  const dirty = Object.keys(drafts[col.id] ?? {}).length > 0;
                  const isExpanded = expandedId === col.id;
                  const enabled = availability.allows("column", col.id);
                  return (
                    <Fragment key={col.id}>
                      <TableRow
                        aria-disabled={!enabled}
                        title={availability.reason("column", col.id)}
                        hover
                        onClick={() => setExpandedId(isExpanded ? null : col.id)}
                        sx={{
                          cursor: "pointer",
                          bgcolor: dirty ? "rgba(0,108,53,0.03)" : undefined,
                          opacity: !enabled || draft.is_hidden ? 0.65 : 1,
                          color: !enabled ? "text.disabled" : undefined,
                          filter: enabled ? undefined : "grayscale(1)",
                        }}
                      >
                        <TableCell
                          sx={{
                            fontFamily: "monospace",
                            fontSize: "0.8rem",
                            py: 0.75,
                            textDecoration: draft.is_hidden ? "line-through" : "none",
                          }}
                        >
                          {col.name}
                        </TableCell>
                        <TableCell sx={{ fontSize: "0.75rem", color: "text.secondary", py: 0.75 }}>
                          {col.data_type}
                        </TableCell>
                        <TableCell sx={{ py: 0.5 }}>
                          <TextField
                            size="small"
                            disabled={!enabled || saving}
                            fullWidth
                            variant="standard"
                            placeholder={col.name}
                            value={draft.display_name}
                            onClick={(e) => e.stopPropagation()}
                            onChange={(e) => patchDraft(col, "display_name", e.target.value)}
                            InputProps={{
                              disableUnderline: !dirty,
                              sx: { fontSize: "0.8rem" },
                            }}
                          />
                        </TableCell>
                        <TableCell sx={{ textAlign: "center", py: 0.5 }}>
                          <Tooltip title={enabled ? t("columns.primaryKeyTooltip") : availability.reason("column", col.id)}>
                            <span><Checkbox
                              size="small"
                              disabled={!enabled || saving}
                              checked={draft.is_primary_key}
                              onClick={(e) => e.stopPropagation()}
                              onChange={(e) => patchDraft(col, "is_primary_key", e.target.checked)}
                              inputProps={{ "aria-label": t("columns.declarePrimaryKey", { name: col.name }) }}
                            /></span>
                          </Tooltip>
                        </TableCell>
                        <TableCell sx={{ textAlign: "center", py: 0.5 }}>
                          <Tooltip
                            title={!enabled ? availability.reason("column", col.id) : draft.is_hidden ? t("columns.hiddenClickToShow") : t("columns.visibleClickToHide")}
                          >
                            <span><Checkbox
                              size="small"
                              disabled={!enabled || saving}
                              checked={draft.is_hidden}
                              onClick={(e) => e.stopPropagation()}
                              onChange={(e) => patchDraft(col, "is_hidden", e.target.checked)}
                              icon={<VisibilityIcon sx={{ fontSize: 16 }} />}
                              checkedIcon={<VisibilityOffIcon sx={{ fontSize: 16 }} />}
                            /></span>
                          </Tooltip>
                        </TableCell>
                      </TableRow>
                      {isExpanded && (
                        <TableRow>
                          <TableCell colSpan={5} sx={{ py: 1, bgcolor: "grey.50" }}>
                            <TextField
                              label={t("columns.businessDescription")}
                              size="small"
                              disabled={!enabled || saving}
                              fullWidth
                              multiline
                              minRows={2}
                              maxRows={4}
                              value={draft.description}
                              onChange={(e) => patchDraft(col, "description", e.target.value)}
                              placeholder={t("columns.businessDescriptionPlaceholder")}
                            />
                          </TableCell>
                        </TableRow>
                      )}
                    </Fragment>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>

          <Box display="flex" justifyContent="flex-end" gap={1}>
            <SyncColumnsButton
              projectId={projectId}
              modelId={modelId}
              table={table}
              connectionId={connectionId}
              label={t("columns.reSync")}
            />
            <Button
              variant="contained"
              size="small"
              disabled={!dirtyColumns.length || saving || hasUnavailableDraft}
              onClick={saveAllDirty}
              startIcon={saving ? <CircularProgress size={14} color="inherit" /> : undefined}
            >
              {saving ? t("columns.saving") : t("columns.save")}
            </Button>
          </Box>
        </Stack>
      )}
    </Box>
  );
}
