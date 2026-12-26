import { useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useT } from "../../../i18n";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  MenuItem,
  Select,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import {
  dimensionsApi,
  measuresApi,
  modelTablesApi,
  tableAttributesApi,
} from "../../../api/client";
import { useTableAttributes, useDimensions, useMeasures, useTargetAvailability } from "../../../api/hooks";
import type {
  MeasureWarning,
  ModelTable,
  TableAttribute,
  TableAnalysis,
} from "../../../api/types";
import type { RenamePreviewRow } from "./AttributeRenameDialog";
import AttributeRenameDialog from "./AttributeRenameDialog";
import { toDisplayName } from "./classifyAttribute";
import { useImpactConfirmedDelete } from "../../Confirm";
import { extractApiError } from "../../../utils/extractApiError";
import { blockedDeleteMessage, ImpactNotConfirmed } from "../../../utils/impactAcknowledgement";
import { codeLabel } from "../modelCodeLabels";

type ColumnRole = "measure" | "dimension" | "date_key" | "ignore" | "none";

interface ColumnDraft {
  id: string;
  name: string;
  dataType: string;
  role: ColumnRole;
  originalRole: ColumnRole;
  isUserDefined: boolean;
}

const COLUMN_ROLE_OPTIONS: { value: ColumnRole; label: string }[] = [
  { value: "measure", label: "columnRole.measure" },
  { value: "dimension", label: "columnRole.dimension" },
  { value: "date_key", label: "columnRole.dateKey" },
  { value: "ignore", label: "columnRole.ignore" },
  { value: "none", label: "columnRole.none" },
];

const ROLE_STYLES: Record<ColumnRole, { color: string; bg: string }> = {
  measure:   { color: "#006C35", bg: "rgba(0,108,53,0.08)" },
  dimension: { color: "#3A5EA8", bg: "rgba(58,94,168,0.08)" },
  date_key:  { color: "#A67C00", bg: "rgba(166,124,0,0.08)" },
  ignore:    { color: "#5A6577", bg: "rgba(90,101,119,0.08)" },
  none:      { color: "#9E9E9E", bg: "transparent" },
};

// The model service counts Unicode code points when validating field names.
const FIELD_NAME_MAX_LENGTH = 255;

function truncateFieldName(name: string, limit = FIELD_NAME_MAX_LENGTH): string {
  return Array.from(name).slice(0, limit).join("");
}

/**
 * Resolve a unique name for a new dimension or measure.
 *
 * Priority:
 *   1. col_name                     (no conflict)
 *   2. {alias}_{col_name}           (alias takes priority over physical name)
 *   3. {physical_name}_{col_name}
 *   4. {alias}_2_{col_name}, {alias}_3_{col_name}, …  (sequential fallback)
 *
 * takenNames is mutated by the caller after each reservation so that names
 * chosen earlier in the same save batch are not reused.
 */
function resolveUniqueName(
  colName: string,
  takenNames: Set<string>,
  alias: string,
  physicalName: string,
): string {
  const prefixedName = (prefix: string, separator: string) => {
    const shortenedPrefix = truncateFieldName(prefix, FIELD_NAME_MAX_LENGTH - separator.length - 1);
    return truncateFieldName(`${shortenedPrefix}${separator}${colName}`);
  };
  const candidates = [
    truncateFieldName(colName),
    prefixedName(alias, "_"),
    prefixedName(physicalName, "_"),
  ];
  for (const name of candidates) {
    if (!takenNames.has(name.toLowerCase())) return name;
  }
  let n = 2;
  for (;;) {
    const name = prefixedName(alias, `_${n}_`);
    if (!takenNames.has(name.toLowerCase())) return name;
    n++;
  }
}

interface Props {
  projectId: string;
  modelId: string;
  sourceId: string;
  table: ModelTable;
}

// Stored state between the preview check and the actual save execution.
interface PendingState {
  contextKey: string;
  takenMeasureNames: Set<string>;
  takenDimNames: Set<string>;
}

export default function ClassificationTab({
  projectId,
  modelId,
  sourceId,
  table,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const attributes = useTableAttributes(projectId, modelId, table.id);
  const measures = useMeasures(projectId, modelId);
  const dimensions = useDimensions(projectId, modelId);

  const [roleDrafts, setRoleDrafts] = useState<Record<string, ColumnRole>>({});
  const [analyzing, setAnalyzing] = useState(false);
  const [analyzeError, setAnalyzeError] = useState<string | null>(null);
  const [analysisInfo, setAnalysisInfo] = useState<string | null>(null);
  const [measureWarnings, setMeasureWarnings] = useState<MeasureWarning[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveSuccess, setSaveSuccess] = useState(false);

  // Pre-save rename preview (new-table conflict dialog).
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewRows, setPreviewRows] = useState<RenamePreviewRow[]>([]);
  const [previewTaken, setPreviewTaken] = useState<Set<string>>(new Set());
  const pendingRef = useRef<PendingState | null>(null);

  const savedColumns = useMemo(() => {
    const tableMeasures = (measures.data ?? []).filter((m) => m.source_table_id === table.id);
    const tableDimensions = (dimensions.data ?? []).filter((d) => d.source_table_id === table.id);
    function resolveRole(col: TableAttribute): ColumnRole {
      const idField = col.is_user_defined ? "user_defined_attribute_id" : "source_column_id";
      if (tableMeasures.some((measure) => measure[idField] === col.id)) return "measure";
      const dim = tableDimensions.find((dimension) => dimension[idField] === col.id);
      if (dim) return dim.is_time_dim ? "date_key" : "dimension";
      return !col.is_user_defined && col.is_hidden ? "ignore" : "none";
    }
    return (attributes.data ?? []).map((col) => ({
      id: col.id,
      name: col.name,
      dataType: col.data_type,
      originalRole: resolveRole(col),
      isUserDefined: col.is_user_defined,
    }));
  }, [attributes.data, dimensions.data, measures.data, table.id]);
  const columns: ColumnDraft[] = savedColumns.map((col) => ({
    ...col,
    role: roleDrafts[col.id] ?? col.originalRole,
  }));

  function setColumnRole(col: ColumnDraft, role: ColumnRole) {
    setRoleDrafts((prev) => {
      const next = { ...prev };
      if (role === col.originalRole) delete next[col.id];
      else next[col.id] = role;
      return next;
    });
    setSaveSuccess(false);
  }

  async function runAutoClassify() {
    if (availability.scoped || !availability.allows("table", table.id)) return;
    const contextKey = availability.contextKey;
    setAnalyzing(true);
    setAnalyzeError(null);
    setAnalysisInfo(null);
    setMeasureWarnings([]);
    setSaveSuccess(false);
    try {
      const result: TableAnalysis = await modelTablesApi.analyze(
        projectId, modelId, sourceId, table.id,
      );
      availability.assertCurrent(contextKey);
      setRoleDrafts((prev) => {
        const next = { ...prev };
        for (const col of columns) {
          const suggestion = result.column_suggestions.find(
            (s) => s.column_id === col.id,
          );
          if (!suggestion) continue;
          const role = suggestion.suggested_role as ColumnRole;
          if (role === col.originalRole) delete next[col.id];
          else next[col.id] = role;
        }
        return next;
      });
      setAnalysisInfo(
        t("classification.confidence", { confidence: result.confidence, reasoning: result.reasoning }),
      );
      if (result.measure_warnings?.length) {
        setMeasureWarnings(result.measure_warnings);
      }
    } catch (err: unknown) {
      setAnalyzeError((err as Error).message ?? t("classification.autoFailed"));
    } finally {
      setAnalyzing(false);
    }
  }

  const rolesChanged = columns.some((c) => c.role !== c.originalRole);
  const dirty = rolesChanged;

  // Physical name stripped of schema prefix (matches the backend convention).
  const physicalBase = table.physical_name.split(".").pop() ?? table.physical_name;

  const confirmedDelete = useImpactConfirmedDelete();

  function saveErrorText(err: unknown): string {
    return err instanceof ImpactNotConfirmed
      ? t("impactGuard.deleteNotConfirmed")
      : blockedDeleteMessage(err, t) ?? extractApiError(err, t("classification.saveFailed"));
  }

  /**
   * Submit all classification changes in one transaction.
   *
   * nameOverrides: map from col.id → user-approved name. When present, the
   * override supersedes the resolver output for that column.
   */
  async function executeSave(
    nameOverrides: Map<string, string>,
    pending: PendingState,
  ) {
    const beforeWrite = () => {
      availability.assertCurrent(pending.contextKey);
      availability.assertAvailable("table", table.id);
      availability.assertAvailable("measure", undefined); // New draft identities have no served verdict.
    };
    beforeWrite();
    const changes = columns.filter((col) => col.role !== col.originalRole).map((col) => {
      const names = col.role === "measure" ? pending.takenMeasureNames : pending.takenDimNames;
      const name = col.isUserDefined ? col.name
        : (nameOverrides.get(col.id) ?? resolveUniqueName(col.name, names, table.alias, physicalBase));
      names.add(name.toLowerCase());
      return {
        attribute_id: col.id,
        attribute_source: col.isUserDefined ? "user_defined_attribute" as const : "physical_column" as const,
        role: col.role, name,
        display_name: truncateFieldName(toDisplayName(name)),
      };
    });
    if (!changes.length) return;
    // Confirmation retries the same atomic batch. Nothing is committed before it.
    const saved = await confirmedDelete((options) => {
      beforeWrite();
      return modelTablesApi.applyClassification(projectId, modelId, sourceId, table.id, changes, options);
    });
    if (!saved) throw new ImpactNotConfirmed();

    await Promise.all([
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["tableAttributes", projectId, modelId, table.id] }),
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] }),
      qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] }),
    ]);
    setRoleDrafts((prev) => {
      const next = { ...prev };
      for (const { attribute_id } of changes) delete next[attribute_id];
      return next;
    });
    setSaveSuccess(true);
    setSaveError(null);
  }

  async function handleSave() {
    if (availability.scoped || !availability.allows("table", table.id)) return;
    const contextKey = availability.contextKey;
    setSaving(true);
    setSaveError(null);
    setSaveSuccess(false);
    try {
      // Fetch fresh name sets — don't rely on the React Query cache.
      const [freshMeasures, freshDimensions] = await Promise.all([
        measuresApi.list(projectId, modelId),
        dimensionsApi.list(projectId, modelId),
      ]);

      availability.assertCurrent(contextKey);
      const takenMeasureNames = new Set(freshMeasures.map((m) => m.name.toLowerCase()));
      const takenDimNames = new Set(freshDimensions.map((d) => d.name.toLowerCase()));
      const pending: PendingState = {
        contextKey,
        takenMeasureNames: new Set(takenMeasureNames),
        takenDimNames: new Set(takenDimNames),
      };

      // Detect columns that would receive an auto-prefixed name.
      const conflicts: RenamePreviewRow[] = [];
      const checkTakenM = new Set(takenMeasureNames);
      const checkTakenD = new Set(takenDimNames);

      for (const col of columns) {
        if (col.role === col.originalRole) continue;
        if (col.isUserDefined) continue;

        if (col.role === "measure") {
          const resolved = resolveUniqueName(col.name, checkTakenM, table.alias, physicalBase);
          checkTakenM.add(resolved.toLowerCase());
          if (resolved !== col.name) {
            conflicts.push({
              type: "measure",
              id: col.id,
              source_column_name: col.name,
              current_name: "",
              suggested_name: resolved,
            });
          }
        } else if (col.role === "dimension" || col.role === "date_key") {
          const resolved = resolveUniqueName(col.name, checkTakenD, table.alias, physicalBase);
          checkTakenD.add(resolved.toLowerCase());
          if (resolved !== col.name) {
            conflicts.push({
              type: "dimension",
              id: col.id,
              source_column_name: col.name,
              current_name: "",
              suggested_name: resolved,
            });
          }
        }
      }

      if (conflicts.length > 0) {
        // Suspend the save; show the rename preview dialog.
        // taken set for the dialog = all model names minus the conflict cols (they're being created).
        const conflictIds = new Set(conflicts.map((c) => c.id));
        // For dialog validation, combine dim+measure name spaces (simpler for the user).
        const dialogTaken = new Set([
          ...freshMeasures.filter((m) => !conflictIds.has(m.id)).map((m) => m.name.toLowerCase()),
          ...freshDimensions.filter((d) => !conflictIds.has(d.id)).map((d) => d.name.toLowerCase()),
        ]);
        pendingRef.current = pending;
        setPreviewRows(conflicts);
        setPreviewTaken(dialogTaken);
        setPreviewOpen(true);
        setSaving(false);
        return;
      }

      await executeSave(new Map(), pending);
    } catch (err: unknown) {
      setSaveError(saveErrorText(err));
    } finally {
      setSaving(false);
    }
  }

  async function handlePreviewApply(
    approved: Array<{ type: string; id: string; name: string }>,
  ) {
    if (!pendingRef.current) return;
    const overrides = new Map(approved.map((r) => [r.id, r.name]));
    setPreviewOpen(false);
    setSaving(true);
    setSaveError(null);
    setSaveSuccess(false);
    try {
      await executeSave(overrides, pendingRef.current);
    } catch (err: unknown) {
      setSaveError(saveErrorText(err));
    } finally {
      setSaving(false);
      pendingRef.current = null;
    }
  }

  function handlePreviewCancel() {
    setPreviewOpen(false);
    pendingRef.current = null;
  }

  // takenNames for dialog — must be declared before any early return (Rules of Hooks).
  const stablePreviewTaken = useMemo(() => previewTaken, [previewTaken]);

  if (attributes.isLoading || measures.isLoading || dimensions.isLoading) {
    return (
      <Box display="flex" justifyContent="center" py={4}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  return (
    <Stack spacing={2} sx={{ pt: 1 }}>
      {analyzeError && (
        <Alert severity="error" onClose={() => setAnalyzeError(null)}>
          {analyzeError}
        </Alert>
      )}
      {saveError && (
        <Alert severity="error" onClose={() => setSaveError(null)}>
          {saveError}
        </Alert>
      )}
      {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
      {saveSuccess && (
        <Alert severity="success" onClose={() => setSaveSuccess(false)}>
          {t("classification.saved")}
        </Alert>
      )}

      {/* Analysis info */}
      {analysisInfo && (
        <Typography variant="caption" color="text.secondary">
          {analysisInfo}
        </Typography>
      )}

      {/* Measure-vs-dimension warnings */}
      {measureWarnings.length > 0 && (
        <Alert severity="warning" onClose={() => setMeasureWarnings([])}>
          <Typography variant="subtitle2" gutterBottom>
            {t("classification.measureWarning", { count: measureWarnings.length })}
          </Typography>
          {measureWarnings.map((w) => (
            <Typography key={w.column_id} variant="caption" display="block" sx={{ ml: 1, mb: 0.5 }}>
              <strong>{w.column_name}</strong> ({codeLabel(t, "measureWarningSeverity", w.severity)}): {w.reason}
            </Typography>
          ))}
        </Alert>
      )}

      {/* Column classification */}
      <Box>
        <Box display="flex" alignItems="center" justifyContent="space-between" mb={1}>
          <Typography variant="subtitle2">{t("classification.title")}</Typography>
          <Button
            size="small"
            variant="outlined"
            startIcon={
              analyzing ? <CircularProgress size={14} /> : <AutoFixHighIcon fontSize="small" />
            }
            onClick={runAutoClassify}
            disabled={analyzing || saving || availability.scoped || !availability.allows("table", table.id)}
          >
            {analyzing ? t("classification.classifying") : t("classification.autoClassify")}
          </Button>
        </Box>
        <Typography variant="caption" color="text.secondary" display="block" mb={1}>
          {t("classification.description")}
        </Typography>

        {columns.length === 0 ? (
          <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>
            {t("classification.noColumns")}
          </Typography>
        ) : (
          <TableContainer
            sx={{ border: 1, borderColor: "divider", borderRadius: 1, maxHeight: 380 }}
          >
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50" }}>
                    {t("classification.colColumn")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 80 }}>
                    {t("classification.colType")}
                  </TableCell>
                  <TableCell sx={{ fontWeight: 600, fontSize: "0.8rem", bgcolor: "grey.50", width: 180 }}>
                    {t("classification.colRole")}
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {columns.map((col) => {
                  const changed = col.role !== col.originalRole;
                  const style = ROLE_STYLES[col.role];
                  return (
                    <TableRow
                      key={col.id}
                      aria-disabled={!availability.allows(col.isUserDefined ? "user_defined_attribute" : "column", col.id)}
                      title={availability.reason(col.isUserDefined ? "user_defined_attribute" : "column", col.id)}
                      sx={{
                        opacity: availability.allows(col.isUserDefined ? "user_defined_attribute" : "column", col.id) ? 1 : 0.45,
                        filter: availability.allows(col.isUserDefined ? "user_defined_attribute" : "column", col.id) ? undefined : "grayscale(1)",
                        bgcolor: changed ? "rgba(0,108,53,0.03)" : undefined,
                        "&:hover": { bgcolor: "action.hover" },
                      }}
                    >
                      <TableCell
                        sx={{
                          fontFamily: "monospace",
                          fontSize: "0.8rem",
                          py: 0.75,
                          textDecoration: col.role === "ignore" ? "line-through" : "none",
                          color: col.isUserDefined
                            ? "secondary.main"
                            : col.role === "ignore"
                              ? "text.disabled"
                              : "text.primary",
                          fontStyle: col.isUserDefined ? "italic" : "normal",
                        }}
                      >
                        {col.isUserDefined ? t("classification.computedPrefix") : ""}{col.name}
                      </TableCell>
                      <TableCell
                        sx={{
                          fontSize: "0.75rem",
                          color: col.isUserDefined ? "secondary.main" : "text.secondary",
                          py: 0.75,
                        }}
                      >
                        {col.dataType}{col.isUserDefined ? t("classification.computedSuffix") : ""}
                      </TableCell>
                      <TableCell sx={{ py: 0.5 }}>
                        <Select inputProps={{ "aria-label": t("classification.roleFor", { column: col.name }) }}
                          size="small"
                          value={col.role}
                          disabled={analyzing || saving || availability.scoped || !availability.allows(col.isUserDefined ? "user_defined_attribute" : "column", col.id)}
                          onChange={(e) => setColumnRole(col, e.target.value as ColumnRole)}
                          sx={{
                            height: 28,
                            fontSize: "0.75rem",
                            fontWeight: 600,
                            color: style.color,
                            bgcolor: style.bg,
                            minWidth: 140,
                            "& .MuiSelect-select": { py: 0.5 },
                          }}
                        >
                          {COLUMN_ROLE_OPTIONS
                            .filter((o) => !col.isUserDefined || o.value !== "ignore")
                            .map((o) => (
                              <MenuItem key={o.value} value={o.value} sx={{ fontSize: "0.8rem" }}>
                                {t(o.label)}
                              </MenuItem>
                            ))}
                        </Select>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </Box>

      {/* Save */}
      <Box display="flex" justifyContent="flex-end" pt={1}>
        <Button
          variant="contained"
          onClick={handleSave}
          disabled={!dirty || analyzing || saving || availability.scoped || !availability.allows("table", table.id)}
          startIcon={saving ? <CircularProgress size={14} color="inherit" /> : undefined}
        >
          {saving ? t("classification.saving") : t("classification.save")}
        </Button>
      </Box>

      {/* Pre-save name conflict preview */}
      <AttributeRenameDialog
        open={previewOpen}
        mode="new-table"
        rows={previewRows}
        takenNames={stablePreviewTaken}
        applying={saving}
        onApply={handlePreviewApply}
        onKeep={handlePreviewCancel}
        onRevert={handlePreviewCancel}
      />
    </Stack>
  );
}
