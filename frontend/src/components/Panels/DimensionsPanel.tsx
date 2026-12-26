import { useBuilderStore } from "../../store/builderStore";
import { useModelEditorStore } from "../../store/useModelEditorStore";
import { searchHighlightSx, useSearchFocus } from "../Builder/useSearchFocus";
import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ManagedInCatalogNote } from "./MetadataAuthority";
import {
  cardinalityFailureLabel,
  columnCardinality,
  distinctLabel,
  distinctTooltip,
  shareLabel,
  shareTooltip,
} from "./columnCardinality";
import { TIME_GRAINS, codeLabel } from "./modelCodeLabels";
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
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Switch,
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
import AccessTimeIcon from "@mui/icons-material/AccessTime";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { calendarApi, dimensionsApi } from "../../api/client";
import { recordCreate, recordUpdate, recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import type { CalendarAssociationEdit } from "../Builder/useCanvasHistory";
import { useAllModelTables, useDimensions, useJoins, useModelSourceStatistics, useSources, useTableAttributes, useTargetAvailability } from "../../api/hooks";
import { useConfirm, useImpactConfirmedDelete } from "../Confirm";
import { blockedDeleteMessage } from "../../utils/impactAcknowledgement";
import { extractApiError } from "../../utils/extractApiError";
import { adaptiveGold, ui } from "../../theme/tokens";
import type { CalendarAssociationRequest, Dimension, DimensionCreate } from "../../api/types";
import DimensionCalendarAssociation, { type CalendarSelection } from "../Builder/DimensionCalendarAssociation";
import PersonaPicker from "../Persona/PersonaPicker";
import { isDateAnchorType } from "@tessallite/shared-ui/utils/dataType";

/**
 * Map a persisted dimension to a create-shaped payload so undo/redo can restore
 * it (Bug-8227). Used to build the inverse op for a delete (re-create) and the
 * prior-values op for an update.
 */
function dimensionToPayload(d: Dimension): Record<string, unknown> {
  // Use ?? null (not ?? undefined) so undo actively resets a newly-set field
  // back to null via the PATCH (Fable review finding 3).
  return {
    name: d.name,
    display_name: d.display_name || d.name,
    description: d.description ?? null,
    display_folder: d.display_folder ?? null,
    source_table_id: d.source_table_id ?? null,
    source_column_name: d.source_column_name ?? null,
    data_type: d.data_type ?? null,
    user_defined_attribute_id: d.user_defined_attribute_id ?? null,
    is_time_dim: d.is_time_dim,
    time_grain: d.time_grain ?? null,
    calc_expression: d.calc_expression ?? null,
  };
}

export default function DimensionsPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId!, modelId!);
  const t = useT();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingDimension, setEditingDimension] = useState<Dimension | null>(null);
  const editingDimId = editingDimension?.id ?? null;
  const [dimName, setDimName] = useState("");
  const [dimDisplay, setDimDisplay] = useState("");
  const [dimDescription, setDimDescription] = useState("");
  const [dimFolder, setDimFolder] = useState("");
  const [dimTableId, setDimTableId] = useState("");
  const [dimAttrId, setDimAttrId] = useState("");
  const [pendingDimAttrName, setPendingDimAttrName] = useState<string | null>(null);
  const [dimIsTime, setDimIsTime] = useState(false);
  const [dimTimeGrain, setDimTimeGrain] = useState("");
  const [dimCalcExpression, setDimCalcExpression] = useState("");
  const [calendarSelection, setCalendarSelection] = useState<CalendarSelection | null>(null);
  // F-026-01: surfaces a failed calendar association. The dimension row
  // itself has been written by the time this fires, so we keep the dialog open
  // and show a retryable error rather than reporting the combined save as
  // successful with the calendar binding silently dropped.
  //
  // Bug-8904 sibling: this used to be a bare boolean, so the panel rendered one
  // fixed sentence no matter WHY the PATCH was refused. The body-FK guards
  // answer 422 with a structured detail ({error_code, field, message}) that
  // names the actual reason — "that calendar belongs to another model" reads
  // very differently from a transport failure. Hold the server's own message
  // so the modeller is told what to fix, with the fixed sentence kept only as
  // the fallback for a failure that carried no message.
  const [calendarError, setCalendarError] = useState<string | null>(null);

  const canEdit = useCanAuthorModel();
  const working = availability.working;
  const catalogueScope = canEdit ? undefined : {
    ...working.scope,
    principalKey: working.ready ? working.scope.principalKey : null,
  };
  const catalogueModelId = canEdit || working.ready ? modelId! : "";
  const authoringModelId = canEdit ? modelId! : "";
  const dimensions = useDimensions(projectId!, catalogueModelId, catalogueScope);
  const searchFocusId = useSearchFocus("dimension", !!dimensions.data);
  const sources = useSources(projectId!, authoringModelId);
  const sourceIds = (sources.data ?? []).map((s) => s.id);
  const allTables = useAllModelTables(projectId!, authoringModelId, sourceIds);
  const joins = useJoins(projectId!, authoringModelId);
  const { columnStatsMap } = useModelSourceStatistics(projectId!, authoringModelId);
  const tableAttributes = useTableAttributes(projectId!, authoringModelId, dimTableId);
  const selectedAttribute = (tableAttributes.data ?? []).find((a) => a.id === dimAttrId);
  const selectedTable = allTables.data?.find((t) => t.id === dimTableId);
  const canAssociateCalendar = !!selectedTable && selectedTable.table_type !== "calendar"
    && !!selectedAttribute && !selectedAttribute.is_user_defined
    && isDateAnchorType(selectedAttribute.data_type) && !availability.scoped;
  const joinedCalendarKeys = canAssociateCalendar ? (joins.data ?? []).flatMap((join) => {
    const opposite = join.left_column_id === dimAttrId
      ? { tableId: join.right_table_id, columnName: join.right_column_name }
      : join.right_column_id === dimAttrId
        ? { tableId: join.left_table_id, columnName: join.left_column_name }
        : null;
    const calendarId = allTables.data?.find((table) => table.id === opposite?.tableId)?.calendar_table_id;
    return opposite && calendarId ? [{ calendarId, columnName: opposite.columnName }] : [];
  }) : [];
  useEffect(() => {
    if (!pendingDimAttrName || !tableAttributes.data || availability.scoped) return;
    const match = tableAttributes.data.find(
      (a) => !a.is_user_defined && a.name === pendingDimAttrName,
    );
    if (match) {
      setDimAttrId(match.id);
    }
    setPendingDimAttrName(null);
  }, [pendingDimAttrName, tableAttributes.data]);

  function buildDimensionPayload(): DimensionCreate {
    return {
      name: dimName,
      display_name: dimDisplay || dimName,
      description: dimDescription.trim() ? dimDescription.trim() : null,
      display_folder: dimFolder.trim() ? dimFolder.trim() : null,
      source_table_id:
        selectedAttribute && !selectedAttribute.is_user_defined
          ? dimTableId || undefined
          : undefined,
      source_column_name:
        selectedAttribute && !selectedAttribute.is_user_defined
          ? selectedAttribute.name
          : undefined,
      user_defined_attribute_id:
        selectedAttribute && selectedAttribute.is_user_defined
          ? dimAttrId
          : undefined,
      is_time_dim: dimIsTime,
      time_grain: dimIsTime && dimTimeGrain ? dimTimeGrain : undefined,
      calc_expression: dimCalcExpression.trim() || null,
    };
  }

  function captureSave() {
    return {
      visit: captureHistoryVisit(),
      projectId: projectId!,
      modelId: modelId!,
      contextKey: availability.contextKey,
      payload: buildDimensionPayload(),
      calendar: canAssociateCalendar && calendarSelection && selectedTable ? {
        sourceId: selectedTable.source_id,
        calendarId: calendarSelection.calendarId,
        request: {
          source_column_id: dimAttrId,
          create_alias: calendarSelection.createAlias,
          alias: calendarSelection.alias,
        } satisfies CalendarAssociationRequest,
      } : null,
    };
  }

  type DimensionSave = ReturnType<typeof captureSave>;

  async function persistCalendarAssociation(save: DimensionSave): Promise<CalendarAssociationEdit | undefined> {
    const { calendar, projectId, modelId } = save;
    if (!calendar) return;
    availability.assertAvailable("table", undefined);
    const changes = await calendarApi.associate(
      projectId, modelId, calendar.sourceId, calendar.calendarId, calendar.request,
    );
    qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, calendar.sourceId] });
    qc.invalidateQueries({ queryKey: ["tableAttributes", projectId, modelId] });
    return changes.join_id ? { ...calendar, changes } : undefined;
  }

  async function finishSave(save: DimensionSave, record: (association?: CalendarAssociationEdit) => void) {
    qc.invalidateQueries({ queryKey: ["dimensions", save.projectId, save.modelId] });
    let association: CalendarAssociationEdit | undefined;
    const stillEditingModel = () => {
      const activeModel = useModelEditorStore.getState().modelId;
      return !activeModel || activeModel === save.modelId;
    };
    if (!stillEditingModel()) return true;
    try {
      availability.assertCurrent(save.contextKey);
      association = await persistCalendarAssociation(save);
    } catch (err) {
      if (!stillEditingModel()) return true;
      setCalendarError(extractApiError(err, t("dimensions.calendarAssociationFailed")));
      record();
      return false;
    }
    if (!stillEditingModel()) return true;
    record(association);
    setDialogOpen(false);
    setEditingDimension(null);
    return true;
  }

  const createDim = useMutation({
    mutationFn: async (save: DimensionSave) => {
      availability.assertCurrent(save.contextKey);
      availability.assertAvailable("dimension", undefined);
      return dimensionsApi.create(save.projectId, save.modelId, save.payload);
    },
    onSuccess: async (created, save) => {
      const finished = await finishSave(save, (association) =>
        recordCreate(save.visit, "dimension", created.id, { ...save.payload }, association));
      // A retry after a partial save updates the dimension that now exists.
      if (!finished) setEditingDimension(created);
    },
  });

  const updateDim = useMutation({
    mutationFn: async (save: DimensionSave & { id: string; priorPayload: Record<string, unknown> }) => {
      const { id, payload, priorPayload } = save;
      availability.assertCurrent(save.contextKey);
      availability.assertAvailable("dimension", id);
      // Served identity permits metadata edits, not a new draft definition.
      const metadataKeys = new Set(["name", "display_name", "description", "display_folder"]);
      if (availability.scoped && Object.entries(payload).some(([key, value]) =>
        !metadataKeys.has(key) && JSON.stringify(value ?? null) !== JSON.stringify(priorPayload[key] ?? null)))
        availability.assertAvailable("dimension", undefined);
      return dimensionsApi.update(save.projectId, save.modelId, id, payload);
    },
    onSuccess: async (updated, save) => {
      const finished = await finishSave(save, (association) =>
        recordUpdate(save.visit, "dimension", save.id, save.priorPayload, { ...save.payload }, undefined, association));
      if (!finished) setEditingDimension(updated);
    },
  });

  const confirmedDelete = useImpactConfirmedDelete();
  const deleteDim = useMutation({
    mutationFn: async (dim: import("../../api/types").Dimension) => {
      const contextKey = availability.contextKey;
      // The service may ask for a confirmation of what the delete does to
      // other objects; null: the modeller did not confirm, nothing changed.
      // Bug-11142: the scope is checked on every send, including the one
      // after the confirmation dialog.
      const deleted = await confirmedDelete((options) => {
        if (options) availability.assertCurrent(contextKey);
        availability.assertAvailable("dimension", dim.id);
        return dimensionsApi.delete(projectId!, modelId!, dim.id, options);
      });
      return deleted ? dim : null;
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (dim, _dim, visit) => {
      if (dim === null) return;
      recordDelete(
        visit,
        "dimension",
        dim.id,
        dimensionToPayload(dim),
      );
      qc.invalidateQueries({
        queryKey: ["dimensions", projectId, modelId],
      });
    },
  });

  const confirm = useConfirm();
  async function handleDeleteDim(dim: import("../../api/types").Dimension) {
    if (!availability.allows("dimension", dim.id)) return;
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("dimensions.deleteTitle"),
      message: (
        <span>
          {t("dimensions.deleteMessage", { name: dim.name })}
        </span>
      ),
      confirmLabel: t("common.delete"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteDim.mutate(dim); }
      catch (err) { useBuilderStore.getState().setGlobalMessage(err instanceof Error ? err.message : t("workingTarget.changed"), "info"); }
    }
  }

  function tableLabel(tableId: string | null) {
    if (!tableId) return null;
    const t = allTables.data?.find((t) => t.id === tableId);
    return t?.alias ?? t?.display_name ?? null;
  }

  function openDialog() {
    // Bug-9156: the previous dialog's save error is not this item's.
    createDim.reset();
    updateDim.reset();
    setEditingDimension(null);
    setDimName("");
    setDimDisplay("");
    setDimDescription("");
    setDimFolder("");
    setDimTableId("");
    setDimAttrId("");
    setPendingDimAttrName(null);
    setDimIsTime(false);
    setDimTimeGrain("");
    setDimCalcExpression("");
    setCalendarSelection(null);
    setCalendarError(null);
    setDialogOpen(true);
  }

  function openEditDialog(dimId: string) {
    if (!availability.allows("dimension", dimId)) return;
    const dim = dimensions.data?.find((d) => d.id === dimId);
    if (!dim) return;
    // Bug-9156: the previous dialog's save error is not this item's.
    createDim.reset();
    updateDim.reset();
    setEditingDimension(dim);
    setDimName(dim.name);
    setDimDisplay(dim.display_name && dim.display_name !== dim.name ? dim.display_name : "");
    setDimDescription(dim.description ?? "");
    setDimFolder(dim.display_folder ?? "");
    setDimTableId(dim.source_table_id ?? "");
    if (dim.user_defined_attribute_id) {
      setDimAttrId(dim.user_defined_attribute_id);
      setPendingDimAttrName(null);
    } else {
      setDimAttrId(dim.source_column_id ?? "");
      setPendingDimAttrName(dim.source_column_id || availability.scoped ? null : dim.source_column_name ?? null);
    }
    setDimIsTime(dim.is_time_dim);
    setDimTimeGrain(dim.time_grain ?? "");
    setDimCalcExpression(dim.calc_expression ?? "");
    setCalendarSelection(null);
    setCalendarError(null);
    setDialogOpen(true);
  }

  return (
    <Box>
      {deleteDim.isError && (
        <Alert severity="error" sx={{ mb: 1 }}>
          {blockedDeleteMessage(deleteDim.error, t) ?? extractApiError(deleteDim.error, t("errors.requestFailed"))}
        </Alert>
      )}
      <Box display="flex" alignItems="center" mb={1.5} gap={1} flexWrap="wrap">
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {t("dimensions.description")}
        </Typography>
        {!canEdit && (
          <PersonaPicker
            projectId={projectId!}
            modelId={modelId!}
            value={working.personaId}
            onChange={working.setPersonaId}
            factGroupValue={working.factGroupId}
            onFactGroupChange={working.setFactGroupId}
            principalKey={working.scope.principalKey}
            disabled={!working.scope.principalKey}
            forAudience
          />
        )}
        {canEdit && (
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            onClick={openDialog}
            sx={{ ml: 1, whiteSpace: "nowrap" }}
          >
            {t("dimensions.add")}
          </Button>
        )}
      </Box>

      {!canEdit && !working.ready ? (
        <Alert severity={working.loading ? "info" : "warning"}>
          {t(working.loading ? "persona.choicesLoading" : "persona.scopeNotReady")}
        </Alert>
      ) : dimensions.isError ? (
        <Alert severity="error">
          {extractApiError(dimensions.error, t("errors.requestFailed"))}
        </Alert>
      ) : dimensions.isLoading ? (
        <CircularProgress size={20} />
      ) : (
        <TableContainer component={Paper} variant="outlined">
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                <TableCell><strong>{t("dimensions.name")}</strong></TableCell>
                <TableCell><strong>{t("dimensions.source")}</strong></TableCell>
                <TableCell><strong>{t("dimensions.type")}</strong></TableCell>
                <TableCell align="right"><strong>{t("dimensions.distinct")}</strong></TableCell>
                <TableCell><strong>{t("dimensions.time")}</strong></TableCell>
                {canEdit && <TableCell />}
              </TableRow>
            </TableHead>
            <TableBody>
              {dimensions.data?.map((d) => {
                const colStats = d.source_column_id ? columnStatsMap[d.source_column_id] : undefined;
                return (
                <TableRow key={d.id} data-search-id={d.id} aria-disabled={!availability.allows("dimension", d.id)}
                  title={availability.reason("dimension", d.id)} sx={{ filter: availability.allows("dimension", d.id) ? undefined : "grayscale(1)", opacity: availability.allows("dimension", d.id) ? 1 : 0.45, ...(searchFocusId === d.id ? searchHighlightSx : {}) }}>
                  <TableCell>
                    <Typography variant="body2" fontWeight={500}>
                      {d.name}
                    </Typography>
                    {d.display_name !== d.name && (
                      <Typography variant="caption" color="text.secondary">
                        {d.display_name}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    {d.calc_expression ? (
                      <Typography variant="caption" sx={{ fontStyle: "italic", color: ui.purple, fontSize: 11 }}>{t("dimensions.sourceCalculated")}</Typography>
                    ) : d.source_column_name || d.user_defined_attribute_name ? (
                      <Typography variant="caption" sx={{ fontFamily: "monospace", fontSize: 11, color: d.user_defined_attribute_name ? ui.purple : ui.muted }}>
                        {`${tableLabel(d.source_table_id) ?? "?"}.${d.user_defined_attribute_name ?? d.source_column_name}`}
                      </Typography>
                    ) : (
                      <Typography variant="caption" color="text.secondary">--</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography variant="caption" color="text.secondary" sx={{ fontSize: 11 }}>
                      {colStats?.data_type ?? d.data_type ?? "--"}
                    </Typography>
                  </TableCell>
                  <TableCell align="right">
                    {colStats ? (() => {
                      const card = columnCardinality(colStats);
                      const failureLabel = cardinalityFailureLabel(t, card);
                      if (colStats.distinct_count == null && !failureLabel) {
                        return <Typography variant="caption" color="text.secondary">--</Typography>;
                      }
                      const tooltip = card.share != null
                        ? shareTooltip(t, colStats, card)
                        : distinctTooltip(t, colStats, card);
                      return (
                        <Tooltip title={tooltip}>
                          <Box
                            component="span"
                            sx={{
                              display: "inline-flex",
                              alignItems: "center",
                              justifyContent: "flex-end",
                              gap: 0.5,
                              flexWrap: "wrap",
                            }}
                          >
                            {colStats.distinct_count != null && (
                              <Typography
                                component="span"
                                variant="caption"
                                sx={{ fontSize: 11, color: card.failed ? ui.red : undefined }}
                              >
                                {distinctLabel(t, colStats, card)}
                                {card.share != null ? ` (${shareLabel(t, card)})` : ""}
                              </Typography>
                            )}
                            {failureLabel && (
                              <Typography
                                component="span"
                                variant="caption"
                                sx={{
                                  px: 0.5,
                                  py: 0.125,
                                  borderRadius: 0.5,
                                  bgcolor: ui.redBg,
                                  color: ui.red,
                                  fontWeight: 500,
                                  fontSize: 10,
                                }}
                              >
                                {failureLabel}
                              </Typography>
                            )}
                          </Box>
                        </Tooltip>
                      );
                    })() : (
                      <Typography variant="caption" color="text.secondary">--</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Box display="flex" gap={0.5} alignItems="center" flexWrap="wrap">
                      {d.is_time_dim && (
                        <Typography component="span" variant="caption" sx={{ display: "inline-flex", alignItems: "center", gap: 0.25, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.goldBg, color: adaptiveGold, fontWeight: 500, fontSize: 11 }}>
                          <AccessTimeIcon sx={{ fontSize: 12 }} /> {d.time_grain ? codeLabel(t, "timeUnit", d.time_grain) : t("dimensions.time")}
                        </Typography>
                      )}
                      {d.high_cardinality && (
                        <Tooltip title={t("dimensions.highCardinalityHelp")}>
                          <Typography component="span" variant="caption" sx={{ display: "inline-flex", alignItems: "center", gap: 0.25, px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: "warning.lighter", color: "warning.dark", fontWeight: 500, fontSize: 11 }}>
                            <WarningAmberIcon sx={{ fontSize: 12 }} /> {t("dimensions.highCardinality")}
                          </Typography>
                        </Tooltip>
                      )}
                    </Box>
                  </TableCell>
                  {canEdit && (
                  <TableCell align="right">
                    <Tooltip title={t("common.edit")}>
                      <IconButton
                        size="small"
                        disabled={!availability.allows("dimension", d.id)}
                        onClick={() => openEditDialog(d.id)}
                      >
                        <EditIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                    <Tooltip title={t("common.delete")}>
                      <IconButton
                        size="small"
                        disabled={!availability.allows("dimension", d.id)}
                        onClick={() => handleDeleteDim(d)}
                      >
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </TableCell>
                  )}
                </TableRow>
                );
              })}
              {dimensions.data?.length === 0 && (
                <TableRow>
                  <TableCell colSpan={canEdit ? 6 : 5}>
                    <Typography variant="body2" color="text.secondary">
                      {t("dimensions.none")}
                    </Typography>
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Dialog
        open={dialogOpen}
        onClose={() => {
          if (!createDim.isPending && !updateDim.isPending) setDialogOpen(false);
        }}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>{editingDimId ? t("dimensions.edit") : t("dimensions.add")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <TextField
            label={t("dimensions.nameLabel")}
            fullWidth
            margin="normal"
            value={dimName}
            onChange={(e) => setDimName(e.target.value)}
            autoFocus
          />
          <TextField
            label={t("common.displayName")}
            fullWidth
            margin="normal"
            value={dimDisplay}
            onChange={(e) => setDimDisplay(e.target.value)}
          />
          <TextField
            label={t("dimensions.businessDescription")}
            fullWidth
            margin="normal"
            multiline
            minRows={2}
            maxRows={6}
            value={dimDescription}
            onChange={(e) => setDimDescription(e.target.value)}
            placeholder={t("dimensions.businessDescriptionPlaceholder")}
          />
          <ManagedInCatalogNote projectId={projectId} property="description" />
          <TextField
            label={t("dimensions.displayFolder")}
            fullWidth
            margin="normal"
            value={dimFolder}
            onChange={(e) => setDimFolder(e.target.value)}
            placeholder={t("dimensions.displayFolderPlaceholder")}
          />

          <Typography variant="subtitle2" sx={{ mt: 2, mb: 0.5 }}>
            {t("dimensions.sourceColumn")}
          </Typography>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("dimensions.tableLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("dimensions.tableLabel") }}
              value={dimTableId}
              label={t("dimensions.tableLabel")}
              onChange={(e) => {
                setDimTableId(e.target.value);
                setDimAttrId("");
                setPendingDimAttrName(null);
                setCalendarSelection(null);
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {allTables.data?.map((t) => (
                <MenuItem key={t.id} value={t.id} disabled={!availability.allows("table", t.id, true)}>
                  {t.alias ?? t.display_name} ({t.physical_name})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!dimTableId}>
            <InputLabel>{t("dimensions.attributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("dimensions.attributeLabel") }}
              value={dimAttrId}
              label={t("dimensions.attributeLabel")}
              onChange={(e) => {
                setDimAttrId(e.target.value);
                setCalendarSelection(null);
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {tableAttributes.data?.map((attr) => (
                <MenuItem key={attr.id} value={attr.id} disabled={!availability.allows(attr.is_user_defined ? "user_defined_attribute" : "column", attr.id)}>
                  {attr.is_user_defined ? `fx ${attr.name}` : attr.name}
                </MenuItem>
              ))}
              {tableAttributes.isLoading && (
                <MenuItem value="" disabled>
                  <CircularProgress size={14} sx={{ mr: 1 }} /> {t("dimensions.loadingAttributes")}
                </MenuItem>
              )}
            </Select>
          </FormControl>

          <Typography variant="subtitle2" sx={{ mt: 2, mb: 0.5 }}>
            {t("dimensions.formulaExpression")}
          </Typography>
          <TextField
            label={t("dimensions.sqlExpression")}
            fullWidth
            margin="dense"
            multiline
            minRows={2}
            maxRows={6}
            value={dimCalcExpression}
            onChange={(e) => setDimCalcExpression(e.target.value)}
            placeholder={t("dimensions.sqlExpressionPlaceholder")}
            helperText={t("dimensions.sqlExpressionHelp")}
            inputProps={{ style: { fontFamily: "monospace", fontSize: 13 } }}
          />

          <Box sx={{ mt: 2 }}>
            <FormControlLabel
              control={
                <Switch
                  checked={dimIsTime}
                  onChange={(e) => setDimIsTime(e.target.checked)}
                />
              }
              label={t("dimensions.timeDimension")}
            />
            {dimIsTime && (
              <FormControl fullWidth margin="dense">
                <InputLabel>{t("dimensions.timeGrainLabel")}</InputLabel>
                <Select inputProps={{ "aria-label": t("dimensions.timeGrainLabel") }}
                  value={dimTimeGrain}
                  label={t("dimensions.timeGrainLabel")}
                  onChange={(e) => setDimTimeGrain(e.target.value)}
                >
                  {TIME_GRAINS.map((g) => (
                    <MenuItem key={g} value={g}>
                      {codeLabel(t, "timeUnit", g)}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            )}
          </Box>

          <DimensionCalendarAssociation
            key={`${dimTableId}:${dimAttrId}`}
            projectId={projectId!}
            modelId={modelId!}
            sourceId={selectedTable?.source_id ?? ""}
            visible={canAssociateCalendar}
            factTableId={selectedTable?.id}
            joinedCalendarKeys={joinedCalendarKeys}
            factDateColumnId={
              selectedAttribute && !selectedAttribute.is_user_defined
                ? selectedAttribute.id
                : undefined
            }
            onCalendarSelect={setCalendarSelection}
          />

          {(createDim.isError || updateDim.isError) && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(
                editingDimId ? updateDim.error : createDim.error,
                t(editingDimId ? "dimensions.updateFailed" : "dimensions.createFailed"),
              )}
            </Alert>
          )}
          {calendarError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {/* The fixed sentence states what the partial save left behind
                  (dimension written, calendar not linked) — the server cannot
                  know that. `calendarError` states WHY the server refused. Both
                  matter, so render both rather than letting the generic string
                  swallow the specific reason. */}
              {t("dimensions.calendarAssociationFailed")}
              {calendarError !== t("dimensions.calendarAssociationFailed") && (
                <Box component="span" sx={{ display: "block", mt: 0.5 }}>
                  {calendarError}
                </Box>
              )}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button disabled={createDim.isPending || updateDim.isPending} onClick={() => setDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => {
              setCalendarError(null);
              const save = captureSave();
              if (editingDimension) {
                updateDim.mutate({ ...save, id: editingDimension.id, priorPayload: dimensionToPayload(editingDimension) });
              } else {
                createDim.mutate(save);
              }
            }}
            disabled={!availability.allows("dimension", editingDimId) || !dimName || createDim.isPending || updateDim.isPending}
          >
            {createDim.isPending || updateDim.isPending ? (
              <CircularProgress size={18} />
            ) : editingDimId ? t("common.save") : t("common.add")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
