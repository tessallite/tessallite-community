import { useBuilderStore } from "../../store/builderStore";
import { searchHighlightSx, useSearchFocus } from "../Builder/useSearchFocus";
import { useEffect, useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "../../i18n";
import { extractApiError } from "../../utils/extractApiError";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  List,
  ListItem,
  ListItemButton,
  Menu,
  MenuItem,
  Paper,
  Select,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
  FormHelperText,
} from "@mui/material";
import AccountTreeOutlinedIcon from "@mui/icons-material/AccountTreeOutlined";
import AddIcon from "@mui/icons-material/Add";
import ArrowDropDownIcon from "@mui/icons-material/ArrowDropDown";
import ArrowDownwardIcon from "@mui/icons-material/ArrowDownward";
import ArrowUpwardIcon from "@mui/icons-material/ArrowUpward";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import { ui } from "../../theme/tokens";
import { hierarchiesApi } from "../../api/client";
import HierarchyTreePreview from "./HierarchyTreePreview";
import PersonaPicker from "../Persona/PersonaPicker";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { recordCreate, recordUpdate, recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import { useConfirm } from "../Confirm";
import { impactAcknowledgementId, impactAcknowledgementMessage } from "../../utils/impactAcknowledgement";
import {
  useAllModelTables,
  useHierarchies,
  useHierarchy,
  useMeasures,
  useDimensions,
  useSources,
  useTableAttributes,
  useTargetAvailability,
} from "../../api/hooks";
import type {
  CalendarType,
  Dimension,
  Hierarchy,
  HierarchyCreate,
  HierarchyDimensionKind,
  HierarchyGenerateDateRequest,
  HierarchyDateConfig,
  HierarchyGenerateSegmentRequest,
  HierarchyKeyEncoding,
  HierarchyLevel,
  HierarchyLevelCreate,
  HierarchyTimeCalc,
  HierarchyTimeUnit,
  HierarchyHealthStatus,
  UnassignedDateColumn,
} from "../../api/types";
import {
  HierarchyHealthIssues,
  hierarchyDisplayStatus,
  hierarchyStatusColor,
  loadHierarchyHealth,
} from "./hierarchyHealth";
import { calendarTypeLabel, calendarTypesQuery } from "../calendarOptions";
import { isDateAnchorType } from "@tessallite/shared-ui/utils/dataType";
import {
  DIMENSION_KINDS,
  HIERARCHY_TYPES,
  TIME_CALCS,
  TIME_UNITS,
  codeLabel,
} from "./modelCodeLabels";

const DATE_TEMPLATES = {
  y_m_d: "hierarchies.grainYearMonthDay",
  y_q_m_d: "hierarchies.grainYearQuarterMonthDay",
  y_h_q_m_d: "hierarchies.grainYearHalfQuarterMonthDay",
} as const;

const MONTH_NAMES = [
  "month.january", "month.february", "month.march", "month.april", "month.may", "month.june",
  "month.july", "month.august", "month.september", "month.october", "month.november", "month.december",
];
// Bug-10719: the named key encodings a month or year level may declare. The
// server validates each declaration against the key type and hierarchy date.
const KEY_ENCODINGS: Array<{ id: HierarchyKeyEncoding; unit: HierarchyTimeUnit }> = [
  { id: "year_month_integer", unit: "month" },
  { id: "year_month_text_dash", unit: "month" },
  { id: "year_month_text_dash_unpadded", unit: "month" },
  { id: "year_month_text", unit: "month" },
  { id: "month_integer", unit: "month" },
  { id: "month_text_padded", unit: "month" },
  { id: "month_text", unit: "month" },
  { id: "month_abbr_en", unit: "month" },
  { id: "month_name_en", unit: "month" },
  { id: "year_integer", unit: "year" },
  { id: "year_text", unit: "year" },
];
function attributeSourceForSelection(isUserDefined: boolean): HierarchyLevelCreate["key_attribute_source"] {
  return isUserDefined ? "user_defined_attribute" : "physical_column";
}

/** A dimension whose values are calendar dates, not period numbers or a time of day. */
export function isPeriodDateDimension(dim: Dimension): boolean {
  return isDateAnchorType(dim.data_type);
}

/** The hierarchy date a time dimension declares (Bug-10719), or null. */
export function dateConfigForDimension(dim: Dimension | undefined): HierarchyDateConfig | null {
  if (!dim) return null;
  if (dim.source_column_id) {
    return { source_attribute_id: dim.source_column_id, source_attribute_source: "physical_column" };
  }
  if (dim.user_defined_attribute_id) {
    return {
      source_attribute_id: dim.user_defined_attribute_id,
      source_attribute_source: "user_defined_attribute",
    };
  }
  return null;
}

function sameDateConfig(a: HierarchyDateConfig | null, b: HierarchyDateConfig | null): boolean {
  return (
    (a?.source_attribute_id ?? null) === (b?.source_attribute_id ?? null) &&
    (a?.source_attribute_source ?? null) === (b?.source_attribute_source ?? null)
  );
}

/**
 * Bug-8314: map a server level row to the create payload the history replayer
 * sends back. The producer (deleteHierarchy) snapshots levels into the undo
 * record's `__levels` key; useCanvasHistory's hierarchy adapter re-creates
 * them with hierarchiesApi.createLevel in ordinal order. Field names must
 * match HierarchyLevelCreate end to end (producer/consumer contract).
 */
export function hierarchyLevelToCreate(level: HierarchyLevel): HierarchyLevelCreate {
  if (!level.key_attribute) throw new Error("Hierarchy level key is unavailable");
  return {
    name: level.name,
    ordinal: level.ordinal,
    key_attribute_id: level.key_attribute.id,
    key_attribute_source: level.key_attribute.source,
    description: level.description ?? undefined,
    time_unit: level.time_unit ?? null,
    allowed_time_calcs: level.allowed_time_calcs ?? [],
    key_encoding: level.key_encoding ?? null,
    attributes: (level.attributes ?? []).map((a) => ({
      attribute_id: a.attribute.id,
      attribute_source: a.attribute.source,
      role: a.role,
    })),
  };
}

// F-016-17: error messages are translated (the caller passes `t`) instead of
// the previous hardcoded English strings shown directly to users.
function parsePositionalSegments(
  raw: string,
  t: (key: string) => string,
): Array<{ name: string; start: number; length: number }> {
  return raw
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const parts = line.split(":").map((p) => p.trim());
      if (parts.length !== 3) {
        throw new Error(t("hierarchies.positionalSegmentFormat"));
      }
      const [name, startRaw, lengthRaw] = parts;
      const start = Number(startRaw);
      const length = Number(lengthRaw);
      if (!name || !Number.isInteger(start) || !Number.isInteger(length) || start < 1 || length < 1) {
        throw new Error(t("hierarchies.positionalSegmentInvalid"));
      }
      return { name, start, length };
    });
}

export default function HierarchiesPanel() {
  const t = useT();
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId!, modelId!);
  // F-026-04: gate every mutation entry point on the shared author capability
  // (editor role AND not a read-only share link), consistent with the other
  // authoring panels.
  const canEdit = useCanAuthorModel();
  const working = availability.working;
  const catalogueScope = canEdit ? undefined : {
    ...working.scope,
    principalKey: working.ready ? working.scope.principalKey : null,
  };
  const catalogueModelId = canEdit || working.ready ? modelId! : "";
  const authoringModelId = canEdit ? modelId! : "";

  const hierarchies = useHierarchies(projectId!, catalogueModelId, catalogueScope);
  const searchFocusId = useSearchFocus("hierarchy", !!hierarchies.data);
  const [selectedHierarchyId, setSelectedHierarchyId] = useState("");
  const selectedHierarchy = useHierarchy(projectId!, catalogueModelId, selectedHierarchyId, catalogueScope);

  const sources = useSources(projectId!, authoringModelId);
  const sourceIds = (sources.data ?? []).map((s) => s.id);
  const allTables = useAllModelTables(projectId!, authoringModelId, sourceIds);
  const measures = useMeasures(projectId!, catalogueModelId, catalogueScope);

  const isTimeHierarchy = useMemo(
    () =>
      selectedHierarchy.data?.dimension_kind === "time" ||
      (selectedHierarchy.data?.levels ?? []).some(
        (l) => !!l.time_unit && l.time_unit !== "none",
      ),
    [selectedHierarchy.data],
  );

  const [newMenuAnchor, setNewMenuAnchor] = useState<null | HTMLElement>(null);

  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [editingHierarchyId, setEditingHierarchyId] = useState<string | null>(null);
  const editingHierarchy = hierarchies.data?.find((hierarchy) => hierarchy.id === editingHierarchyId);
  // The hierarchy whose period date the edit dialog is waiting for. A reply
  // for any other hierarchy is ignored (Bug-10860).
  const periodDateRequestRef = useRef<string | null>(null);
  const [newHierarchyName, setNewHierarchyName] = useState("");
  const [newHierarchyDescription, setNewHierarchyDescription] = useState("");
  const [newHierarchyType, setNewHierarchyType] = useState<HierarchyCreate["type"]>("explicit");
  const [newHierarchyDimensionKind, setNewHierarchyDimensionKind] = useState<HierarchyDimensionKind | "">("");
  const [newCalendarType, setNewCalendarType] = useState<CalendarType | "">("");
  const [newFiscalStartMonth, setNewFiscalStartMonth] = useState<number | "">(1);
  const [newIsDefaultTime, setNewIsDefaultTime] = useState(false);
  const isTimeKindDraft =
    newHierarchyDimensionKind === "time" || newHierarchyType === "date_embedded";
  // null = the modeller has not touched the date picker; the loaded date stands.
  const [newDateDimensionId, setNewDateDimensionId] = useState<string | null>(null);
  const [loadedDateConfig, setLoadedDateConfig] = useState<HierarchyDateConfig | null>(null);
  const declaresPeriodDate = newHierarchyType === "explicit" && newHierarchyDimensionKind === "time";
  const modelDimensions = useDimensions(projectId!, catalogueModelId, catalogueScope);
  const timeDimensions = useMemo(
    () => (modelDimensions.data ?? []).filter(
      (d) => isPeriodDateDimension(d) && dateConfigForDimension(d),
    ),
    [modelDimensions.data],
  );
  const newDateConfig =
    newDateDimensionId === null
      ? loadedDateConfig
      : dateConfigForDimension(timeDimensions.find((d) => d.id === newDateDimensionId));
  const shownDateDimensionId =
    newDateDimensionId ??
    timeDimensions.find((d) => sameDateConfig(dateConfigForDimension(d), loadedDateConfig))?.id ??
    "";

  const [dateDialogOpen, setDateDialogOpen] = useState(false);
  const [dateHierarchyName, setDateHierarchyName] = useState("");
  const [dateHierarchyDescription, setDateHierarchyDescription] = useState("");
  const [dateSourceTableId, setDateSourceTableId] = useState("");
  const [dateSourceAttributeId, setDateSourceAttributeId] = useState("");
  const [dateTemplate, setDateTemplate] = useState<HierarchyGenerateDateRequest["template"]>("y_m_d");
  const [dateCalendarType, setDateCalendarType] = useState<CalendarType | "">("");
  const dateUsesIsoWeeks = dateCalendarType === "iso_week";
  const [dateFiscalStartMonth, setDateFiscalStartMonth] = useState<number | "">(1);
  const dateTableAttributes = useTableAttributes(projectId!, modelId!, dateSourceTableId);
  const selectedDateAttribute = (dateTableAttributes.data ?? []).find(
    (a) => a.id === dateSourceAttributeId,
  );

  const expressionSourceId = allTables.data?.find((table) => table.id === dateSourceTableId)?.source_id;
  const periodDateTableId = timeDimensions.find((dimension) => dimension.id === shownDateDimensionId)?.source_table_id;
  const periodDateSourceId = allTables.data?.find((table) => table.id === periodDateTableId)?.source_id;
  const dateCalendarTypesQuery = useQuery({
    ...calendarTypesQuery(projectId!, authoringModelId, expressionSourceId ?? ""),
    enabled: dateDialogOpen && Boolean(expressionSourceId),
  });
  const dateCalendarTypes = (dateCalendarTypesQuery.data ?? []).filter(
    (type) => type.available && type.supports_expressions,
  );
  const metadataCalendarTypesQueries = useQueries({
    queries: (periodDateTableId ? (periodDateSourceId ? [periodDateSourceId] : []) : sourceIds).map((id) => ({
      ...calendarTypesQuery(projectId!, authoringModelId, id),
      enabled: createDialogOpen && isTimeKindDraft,
    })),
  });
  const metadataCalendarTypes = [...new Set(metadataCalendarTypesQueries.flatMap(
    (query) => (query.data ?? []).filter((type) => type.available).map((type) => type.calendar_type),
  ))];
  const metadataTypeUnavailable = newCalendarType !== "" && !metadataCalendarTypes.includes(newCalendarType);

  const [segmentDialogOpen, setSegmentDialogOpen] = useState(false);
  const [segmentHierarchyName, setSegmentHierarchyName] = useState("");
  const [segmentHierarchyDescription, setSegmentHierarchyDescription] = useState("");
  const [segmentSourceTableId, setSegmentSourceTableId] = useState("");
  const [segmentSourceAttributeId, setSegmentSourceAttributeId] = useState("");
  const [segmentMode, setSegmentMode] = useState<HierarchyGenerateSegmentRequest["mode"]>("delimiter");
  const [segmentDelimiter, setSegmentDelimiter] = useState("-");
  const [segmentLevelNames, setSegmentLevelNames] = useState("Group, Category, Detail");
  const [segmentPositions, setSegmentPositions] = useState("Group:1:2\nCategory:3:2\nDetail:5:2");
  const segmentTableAttributes = useTableAttributes(projectId!, modelId!, segmentSourceTableId);
  const selectedSegmentAttribute = (segmentTableAttributes.data ?? []).find(
    (a) => a.id === segmentSourceAttributeId,
  );

  const healthQuery = useQuery({
    queryKey: ["hierarchy-health", projectId, modelId, !availability.scoped ? "members" : "metadata", ...(availability.scoped ? [availability.contextKey] : [])],
    queryFn: () => loadHierarchyHealth(projectId!, modelId!, !availability.scoped),
    enabled: canEdit && !!projectId && !!modelId,
  });
  // Bug-8291: the probe outcome travels WITH the payload. It is never
  // re-derived from `canEdit` at render time, because the global role does not
  // decide whether the model binding actually allowed the probe.
  const diagnostics = canEdit ? healthQuery.data : undefined;
  const memberProbe = diagnostics?.memberProbe ?? null;
  const healthById = useMemo(() => {
    const m = new Map<string, HierarchyHealthStatus>();
    for (const h of diagnostics?.entries ?? []) m.set(h.hierarchy_id, h);
    return m;
  }, [diagnostics]);

  const calendarModelTables = useMemo(
    () => (allTables.data ?? []).filter((t) => t.table_type === "calendar"),
    [allTables.data],
  );

  const [dateIntelOpen, setDateIntelOpen] = useState(false);
  const [dateIntelSelected, setDateIntelSelected] = useState<Set<string>>(new Set());
  const [dateIntelGrain, setDateIntelGrain] = useState("y_m_d");
  const [dateIntelCalendarId, setDateIntelCalendarId] = useState("");
  const dateIntelCalendar = calendarModelTables.find((table) => table.id === dateIntelCalendarId);

  const dateIntelCols = useQuery<UnassignedDateColumn[]>({
    queryKey: ["unassigned-dates-intel", projectId, modelId],
    queryFn: () => hierarchiesApi.listUnassignedDates(projectId!, modelId!),
    enabled: dateIntelOpen,
  });

  const [levelDialogOpen, setLevelDialogOpen] = useState(false);
  const [editingLevelId, setEditingLevelId] = useState<string | null>(null);
  const [levelName, setLevelName] = useState("");
  const [levelTableId, setLevelTableId] = useState("");
  const [levelKeyAttributeId, setLevelKeyAttributeId] = useState("");
  const [levelDisplayAttributeId, setLevelDisplayAttributeId] = useState("");
  // A saved reference is form data, independent of the async options list.
  const [levelComparisonAttribute, setLevelComparisonAttribute] = useState<
    Pick<NonNullable<HierarchyLevel["key_attribute"]>, "id" | "source" | "name"> | null
  >(null);
  const [levelPreservedAttributes, setLevelPreservedAttributes] = useState<HierarchyLevelCreate["attributes"]>([]);
  const [levelTimeUnit, setLevelTimeUnit] = useState<HierarchyTimeUnit | "">("");
  const [levelAllowedCalcs, setLevelAllowedCalcs] = useState<HierarchyTimeCalc[]>([]);
  const [levelKeyEncoding, setLevelKeyEncoding] = useState<HierarchyKeyEncoding | "">("");
  const levelKeyEncodings = KEY_ENCODINGS.filter((e) => e.unit === levelTimeUnit);
  const levelTableAttributes = useTableAttributes(projectId!, modelId!, levelTableId);
  const selectedLevelKeyAttr = (levelTableAttributes.data ?? []).find((a) => a.id === levelKeyAttributeId);
  const selectedLevelDisplayAttr = (levelTableAttributes.data ?? []).find(
    (a) => a.id === levelDisplayAttributeId,
  );
  const comparisonAttributes = (levelTableAttributes.data ?? []).filter((a) =>
    (modelDimensions.data ?? []).some((d) => a.is_user_defined
      ? d.user_defined_attribute_id === a.id : d.source_column_id === a.id),
  );
  const levelAttributes: HierarchyLevelCreate["attributes"] = [
    ...(levelPreservedAttributes ?? []),
    ...(selectedLevelDisplayAttr ? [{
      attribute_id: selectedLevelDisplayAttr.id,
      attribute_source: attributeSourceForSelection(selectedLevelDisplayAttr.is_user_defined),
      role: "display" as const,
    }] : []),
    ...(levelComparisonAttribute ? [{
      attribute_id: levelComparisonAttribute.id,
      attribute_source: levelComparisonAttribute.source,
      role: "comparison" as const,
    }] : []),
  ];

  const refreshHierarchyQueries = () => {
    qc.invalidateQueries({ queryKey: ["hierarchies", projectId, modelId] });
    if (selectedHierarchyId) {
      qc.invalidateQueries({
        queryKey: ["hierarchy", projectId, modelId, selectedHierarchyId],
      });
    }
    qc.invalidateQueries({ queryKey: ["tableAttributes", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["dimensions", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["sources", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
    // Date/time-intelligence generation provisions calendar aliases AND joins
    // (alias -> fact) on the backend. The ERD canvas draws edges from this
    // query, so it must be refreshed or the new links stay hidden until the
    // model is closed and reopened.
    qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] });
    // Bug-8512: every hierarchy/level mutation can change the health verdict
    // (a new level pair to probe, a fixed dangling key attribute, a removed
    // empty hierarchy). Without this the status dot and the diagnostics list
    // kept showing the pre-edit result until the panel was remounted. The
    // prefix matches both the "members" and "metadata" probe-scoped keys.
    qc.invalidateQueries({ queryKey: ["hierarchy-health", projectId, modelId] });
    for (const sourceId of sourceIds) {
      qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
    }
  };

  const createHierarchy = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("hierarchy", undefined);
      const payload = {
        name: newHierarchyName,
        type: newHierarchyType,
        dimension_kind: newHierarchyDimensionKind || null,
        description: newHierarchyDescription || undefined,
        calendar_type: newCalendarType || null,
        fiscal_year_start_month:
          newCalendarType === "fiscal" && newFiscalStartMonth
            ? Number(newFiscalStartMonth)
            : null,
        ...(declaresPeriodDate && newDateConfig ? { date_config: newDateConfig } : {}),
        is_default_time: isTimeKindDraft && newIsDefaultTime,
      };
      const created = await hierarchiesApi.create(projectId!, modelId!, payload);
      return { created, payload };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ created, payload }, _variables, visit) => {
      // Bug-8227: record the create so undo removes it / redo re-creates it.
      recordCreate(visit, "hierarchy", created.id, payload as unknown as Record<string, unknown>);
      refreshHierarchyQueries();
      setSelectedHierarchyId(created.id);
      closeHierarchyDialog();
    },
  });

  const updateHierarchy = useMutation({
    mutationFn: async () => {
      if (!editingHierarchyId) {
        throw new Error("No hierarchy selected for edit");
      }
      availability.assertAvailable("hierarchy", editingHierarchyId);
      const dateChanged = declaresPeriodDate && !sameDateConfig(newDateConfig, loadedDateConfig);
      const payload = {
        name: newHierarchyName,
        type: newHierarchyType,
        dimension_kind: newHierarchyDimensionKind || null,
        description: newHierarchyDescription || null,
        calendar_type: newCalendarType || null,
        fiscal_year_start_month:
          newCalendarType === "fiscal" && newFiscalStartMonth
            ? Number(newFiscalStartMonth)
            : null,
        ...(dateChanged ? { date_config: newDateConfig } : {}),
        is_default_time: isTimeKindDraft && newIsDefaultTime,
      };
      // Bug-8227: capture the prior header so undo restores its field values.
      const prior = editingHierarchy;
      const priorPayload = prior
        ? {
            name: prior.name,
            type: prior.type,
            dimension_kind: prior.dimension_kind ?? null,
            description: prior.description ?? null,
            calendar_type: prior.calendar_type ?? null,
            fiscal_year_start_month: prior.fiscal_year_start_month ?? null,
            ...(dateChanged ? { date_config: loadedDateConfig } : {}),
            is_default_time: Boolean(prior.is_default_time),
          }
        : null;
      const contextKey = availability.contextKey;
      const assertScope = () => {
        if (availability.scoped && (!priorPayload || Object.entries(payload).some(([key, value]) =>
          !["name", "description"].includes(key) &&
          JSON.stringify(value ?? null) !== JSON.stringify((priorPayload as Record<string, unknown>)[key] ?? null))))
          availability.assertAvailable("hierarchy", undefined);
      };
      assertScope();
      try {
        await hierarchiesApi.update(projectId!, modelId!, editingHierarchyId, payload);
      } catch (err) {
        // Changing the period date of a hierarchy that time variants take
        // their periods from: the service states what happens to them and
        // waits for a confirmation before it applies the change.
        const warning = impactAcknowledgementMessage(err);
        const analysisId = impactAcknowledgementId(err);
        if (warning === null || analysisId === null) throw err;
        const confirmed = await confirm({
          title: t("hierarchies.periodDateChangeConfirmTitle"),
          message: warning,
          confirmLabel: t("hierarchies.periodDateChangeConfirmButton"),
        });
        if (!confirmed) return null;
      // Bug-11142: the scope is checked again after the confirmation dialog.
        availability.assertCurrent(contextKey);
        assertScope();
        await hierarchiesApi.update(projectId!, modelId!, editingHierarchyId, payload, {
          impactAnalysisIds: [analysisId],
        });
      }
      return { id: editingHierarchyId, payload, priorPayload };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (result, _variables, visit) => {
      // null: the modeller did not confirm; the dialog stays open, unchanged.
      if (result === null) return;
      const { id, payload, priorPayload } = result;
      if (priorPayload) {
        recordUpdate(
          visit,
          "hierarchy",
          id,
          priorPayload as unknown as Record<string, unknown>,
          payload as unknown as Record<string, unknown>,
        );
      }
      refreshHierarchyQueries();
      closeHierarchyDialog();
    },
  });

  const deleteHierarchy = useMutation({
    mutationFn: async (hierarchy: Hierarchy) => {
      availability.assertAvailable("hierarchy", hierarchy.id);
      const contextKey = availability.contextKey;
      // Bug-8314: snapshot the drill levels BEFORE the delete so undo can
      // re-create them. The list row carries only header fields (level_count /
      // level_names), not the level definitions. FAIL CLOSED (B1 witness A):
      // a failed snapshot blocks the delete — proceeding would record a
      // header-only undo and make the drill levels permanently lost. The
      // rejection propagates to the mutation error state and is surfaced.
      const levels = await hierarchiesApi.listLevels(
        projectId!,
        modelId!,
        hierarchy.id,
      );
      // Bug-10884: the period date lives on the hierarchy detail, not on the
      // list row. Undo needs it: a level key format is not accepted without
      // it, and without it the restored hierarchy would lose its period date.
      // Same fail-closed rule as the level snapshot.
      const detail = await hierarchiesApi.get(projectId!, modelId!, hierarchy.id);
      const dateConfig = (detail.date_config ?? null) as HierarchyDateConfig | null;
      const generatedDate = detail.type === "date_embedded" && typeof detail.date_config?.template === "string";
      availability.assertCurrent(contextKey);
      availability.assertAvailable("hierarchy", hierarchy.id);
      levels.forEach((level) => availability.assertAvailable("hierarchy_level", level.id));
      const levelsForUndo = generatedDate ? null : levels.map(hierarchyLevelToCreate);
      await hierarchiesApi.delete(projectId!, modelId!, hierarchy.id);
      return { hierarchy, levelsForUndo, dateConfig };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ hierarchy, levelsForUndo, dateConfig }, _hierarchy, visit) => {
      // Deleting a generated date hierarchy can delete the attributes that undo would reference.
      if (levelsForUndo) {
        recordDelete(visit, "hierarchy", hierarchy.id, {
          name: hierarchy.name,
          type: hierarchy.type,
          dimension_kind: hierarchy.dimension_kind ?? null,
          description: hierarchy.description ?? undefined,
          calendar_type: hierarchy.calendar_type ?? null,
          fiscal_year_start_month: hierarchy.fiscal_year_start_month ?? null,
          ...(dateConfig?.source_attribute_id ? { date_config: dateConfig } : {}),
          is_default_time: Boolean(hierarchy.is_default_time),
          __levels: levelsForUndo,
        });
      }
      refreshHierarchyQueries();
      if (selectedHierarchyId === hierarchy.id) {
        setSelectedHierarchyId("");
      }
    },
  });

  const createLevel = useMutation({
    mutationFn: () => {
      availability.assertAvailable("hierarchy_level", undefined);
      if (!selectedHierarchyId || !selectedLevelKeyAttr) {
        throw new Error("Hierarchy and key attribute are required");
      }
      const existingLevels = selectedHierarchy.data?.levels ?? [];
      const payload: HierarchyLevelCreate = {
        name: levelName,
        ordinal: existingLevels.length,
        key_attribute_id: levelKeyAttributeId,
        key_attribute_source: attributeSourceForSelection(selectedLevelKeyAttr.is_user_defined),
        time_unit: levelTimeUnit || null,
        allowed_time_calcs: levelAllowedCalcs,
        key_encoding: levelKeyEncoding || null,
        attributes: levelAttributes,
      };
      return hierarchiesApi.createLevel(projectId!, modelId!, selectedHierarchyId, payload);
    },
    onSuccess: () => {
      refreshHierarchyQueries();
      setLevelDialogOpen(false);
    },
  });

  const updateLevel = useMutation({
    mutationFn: () => {
      availability.assertAvailable("hierarchy", selectedHierarchyId);
      availability.assertAvailable("hierarchy_level", editingLevelId);
      // Level form changes the backing definition; no served draft verdict exists.
      if (availability.scoped) availability.assertAvailable("hierarchy_level", undefined);
      if (!selectedHierarchyId || !editingLevelId || !selectedLevelKeyAttr) {
        throw new Error("Hierarchy, level, and key attribute are required");
      }
      return hierarchiesApi.updateLevel(
        projectId!,
        modelId!,
        selectedHierarchyId,
        editingLevelId,
        {
          name: levelName,
          key_attribute_id: levelKeyAttributeId,
          key_attribute_source: attributeSourceForSelection(
            selectedLevelKeyAttr.is_user_defined,
          ),
          time_unit: levelTimeUnit || null,
          allowed_time_calcs: levelAllowedCalcs,
          key_encoding: levelKeyEncoding || null,
          attributes: levelAttributes,
        },
      );
    },
    onSuccess: () => {
      refreshHierarchyQueries();
      setLevelDialogOpen(false);
      setEditingLevelId(null);
    },
  });

  const deleteLevel = useMutation({
    mutationFn: (levelId: string) => {
      availability.assertAvailable("hierarchy", selectedHierarchyId);
      availability.assertAvailable("hierarchy_level", levelId);
      return hierarchiesApi.deleteLevel(projectId!, modelId!, selectedHierarchyId, levelId);
    },
    onSuccess: () => {
      refreshHierarchyQueries();
    },
  });

  const reorderLevels = useMutation({
    mutationFn: (orderedLevelIds: string[]) => {
      availability.assertAvailable("hierarchy", selectedHierarchyId);
      orderedLevelIds.forEach((id) => availability.assertAvailable("hierarchy_level", id));
      return hierarchiesApi.reorderLevels(projectId!, modelId!, selectedHierarchyId, {
        level_ids_in_order: orderedLevelIds,
      });
    },
    onSuccess: () => {
      refreshHierarchyQueries();
    },
  });

  const generateDateHierarchy = useMutation({
    mutationFn: () => {
      availability.assertAvailable("hierarchy", undefined);
      if (!selectedDateAttribute) {
        throw new Error("Date source attribute is required");
      }
      return hierarchiesApi.generateDate(projectId!, modelId!, {
        name: dateHierarchyName,
        description: dateHierarchyDescription || undefined,
        template: dateUsesIsoWeeks ? "y_w_d" : dateTemplate,
        source_attribute_id: selectedDateAttribute.id,
        source_attribute_source: attributeSourceForSelection(selectedDateAttribute.is_user_defined),
        calendar_type: dateCalendarType || null,
        fiscal_year_start_month:
          dateCalendarType === "fiscal" && dateFiscalStartMonth
            ? dateFiscalStartMonth
            : null,
      });
    },
    onSuccess: (res) => {
      refreshHierarchyQueries();
      setSelectedHierarchyId(res.hierarchy.id);
      setDateDialogOpen(false);
    },
  });

  const generateSegmentHierarchy = useMutation({
    mutationFn: () => {
      availability.assertAvailable("hierarchy", undefined);
      if (!selectedSegmentAttribute) {
        throw new Error("Segment source attribute is required");
      }
      const payload: HierarchyGenerateSegmentRequest = {
        name: segmentHierarchyName,
        description: segmentHierarchyDescription || undefined,
        source_attribute_id: selectedSegmentAttribute.id,
        source_attribute_source: attributeSourceForSelection(selectedSegmentAttribute.is_user_defined),
        mode: segmentMode,
      };
      if (segmentMode === "delimiter") {
        const levels = segmentLevelNames
          .split(",")
          .map((v) => v.trim())
          .filter(Boolean)
          .map((name) => ({ name }));
        if (levels.length < 2) {
          throw new Error(t("hierarchies.delimiterTwoLevels"));
        }
        payload.delimiter = segmentDelimiter;
        payload.levels = levels;
      } else {
        const segments = parsePositionalSegments(segmentPositions, t);
        if (segments.length < 2) {
          throw new Error(t("hierarchies.positionalTwoSegments"));
        }
        payload.segments = segments;
      }
      return hierarchiesApi.generateSegment(projectId!, modelId!, payload);
    },
    onSuccess: (res) => {
      refreshHierarchyQueries();
      setSelectedHierarchyId(res.hierarchy.id);
      setSegmentDialogOpen(false);
    },
  });

  const dateIntelMut = useMutation({
    mutationFn: () => {
      availability.assertAvailable("hierarchy", undefined);
      // A registered calendar generates all of its own levels; only an
      // unregistered date spine needs the chosen grain.
      return hierarchiesApi.batchCreateDate(projectId!, modelId!, {
        ...(dateIntelCalendar?.calendar_table_id ? {} : { grain: dateIntelGrain }),
        calendar_table_id: dateIntelCalendarId,
        column_ids: Array.from(dateIntelSelected),
      });
    },
    onSuccess: () => {
      refreshHierarchyQueries();
      setDateIntelOpen(false);
    },
  });

  const confirm = useConfirm();
  async function handleDeleteHierarchy(hierarchy: Hierarchy) {
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("hierarchies.deleteConfirm"),
      message: (
        <span>
          {t("hierarchies.deleteMessage", { name: hierarchy.name })}
        </span>
      ),
      confirmLabel: t("hierarchies.delete"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteHierarchy.mutate(hierarchy); }
      catch (err) { useBuilderStore.getState().setGlobalMessage(err instanceof Error ? err.message : t("workingTarget.changed"), "info"); }
    }
  }
  async function handleDeleteLevel(id: string, lvlName: string) {
    const contextKey = availability.contextKey;
    const ok = await confirm({
      title: t("hierarchies.deleteLevelConfirm"),
      message: (
        <span>
          {t("hierarchies.deleteLevelMessage", { name: lvlName })}
        </span>
      ),
      confirmLabel: t("hierarchies.deleteLevel"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteLevel.mutate(id); }
      catch (err) { useBuilderStore.getState().setGlobalMessage(err instanceof Error ? err.message : t("workingTarget.changed"), "info"); }
    }
  }
  function openCreateDialog() {
    // Bug-9156: the previous dialog's save error is not this item's.
    createHierarchy.reset();
    updateHierarchy.reset();
    setEditingHierarchyId(null);
    setNewHierarchyName("");
    setNewHierarchyDescription("");
    setNewHierarchyType("explicit");
    setNewHierarchyDimensionKind("");
    setNewCalendarType("");
    setNewFiscalStartMonth(1);
    setNewIsDefaultTime(false);
    setNewDateDimensionId(null);
    setLoadedDateConfig(null);
    periodDateRequestRef.current = null;
    setCreateDialogOpen(true);
  }

  function openEditHierarchyDialog(h: Hierarchy) {
    if (!availability.allows("hierarchy", h.id)) return;
    // Bug-9156: the previous dialog's save error is not this item's.
    createHierarchy.reset();
    updateHierarchy.reset();
    setEditingHierarchyId(h.id);
    setNewHierarchyName(h.name);
    setNewHierarchyDescription(h.description ?? "");
    setNewHierarchyType(h.type);
    setNewHierarchyDimensionKind((h.dimension_kind ?? "") as HierarchyDimensionKind | "");
    setNewCalendarType((h.calendar_type ?? "") as CalendarType | "");
    setNewFiscalStartMonth(h.fiscal_year_start_month ?? 1);
    setNewIsDefaultTime(Boolean(h.is_default_time));
    setNewDateDimensionId(null);
    setLoadedDateConfig(null);
    setCreateDialogOpen(true);
    periodDateRequestRef.current = h.id;
    if (h.type === "explicit") {
      void hierarchiesApi.get(projectId!, modelId!, h.id).then((detail) => {
        if (periodDateRequestRef.current !== h.id) return;
        const config = detail.date_config as HierarchyDateConfig | null | undefined;
        if (config?.source_attribute_id) setLoadedDateConfig(config);
      });
    }
  }

  function closeHierarchyDialog() {
    periodDateRequestRef.current = null;
    setCreateDialogOpen(false);
    setEditingHierarchyId(null);
  }

  function openGenerateDateDialog() {
    setDateHierarchyName("");
    setDateHierarchyDescription("");
    setDateSourceTableId("");
    setDateSourceAttributeId("");
    setDateTemplate("y_m_d");
    setDateCalendarType("");
    setDateFiscalStartMonth(1);
    setDateDialogOpen(true);
  }

  function openGenerateSegmentDialog() {
    setSegmentHierarchyName("");
    setSegmentHierarchyDescription("");
    setSegmentSourceTableId("");
    setSegmentSourceAttributeId("");
    setSegmentMode("delimiter");
    setSegmentDelimiter("-");
    setSegmentLevelNames("Group, Category, Detail");
    setSegmentPositions("Group:1:2\nCategory:3:2\nDetail:5:2");
    setSegmentDialogOpen(true);
  }

  function openAddLevelDialog() {
    // Bug-9156: the previous dialog's save error is not this item's.
    createLevel.reset();
    updateLevel.reset();
    setEditingLevelId(null);
    setLevelName("");
    setLevelTableId("");
    setLevelKeyAttributeId("");
    setLevelDisplayAttributeId("");
    setLevelComparisonAttribute(null);
    setLevelPreservedAttributes([]);
    setLevelTimeUnit("");
    setLevelAllowedCalcs([]);
    setLevelKeyEncoding("");
    setLevelDialogOpen(true);
  }

  function openEditLevelDialog(level: HierarchyLevel) {
    if (!level.key_attribute || !availability.allows("hierarchy_level", level.id)) return;
    // Bug-9156: the previous dialog's save error is not this item's.
    createLevel.reset();
    updateLevel.reset();
    setEditingLevelId(level.id);
    setLevelName(level.name);
    setLevelTableId(level.key_attribute.table_id);
    setLevelKeyAttributeId(level.key_attribute.id);
    const displayAttr = level.attributes.find((a) => a.role === "display");
    setLevelDisplayAttributeId(displayAttr?.attribute.id ?? "");
    setLevelComparisonAttribute(level.attributes.find((a) => a.role === "comparison")?.attribute ?? null);
    setLevelPreservedAttributes(hierarchyLevelToCreate(level).attributes?.filter((a) => a.role === "filter") ?? []);
    setLevelTimeUnit(level.time_unit ?? "");
    setLevelAllowedCalcs(level.allowed_time_calcs ?? []);
    setLevelKeyEncoding(level.key_encoding ?? "");
    setLevelDialogOpen(true);
  }

  function moveLevel(levelId: string, direction: -1 | 1) {
    if (!selectedHierarchy.data) return;
    const ordered = selectedHierarchy.data.levels.slice().sort((a, b) => a.ordinal - b.ordinal);
    const idx = ordered.findIndex((l) => l.id === levelId);
    if (idx < 0) return;
    const target = idx + direction;
    if (target < 0 || target >= ordered.length) return;
    const swapped = ordered.slice();
    const tmp = swapped[idx];
    swapped[idx] = swapped[target];
    swapped[target] = tmp;
    reorderLevels.mutate(swapped.map((l) => l.id));
  }

  const sortedLevels = useMemo(
    () => (selectedHierarchy.data?.levels ?? []).slice().sort((a, b) => a.ordinal - b.ordinal),
    [selectedHierarchy.data],
  );


  return (
    <Box sx={{ display: "flex", gap: 0, alignItems: "flex-start" }}>
      {/* ── Left pane: list ── */}
      <Box
        sx={{
          width: "40%",
          maxWidth: 360,
          flexShrink: 0,
          borderRight: 1,
          borderColor: "divider",
          pr: 2,
        }}
      >
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          {t("hierarchies.description")}
        </Typography>

        {!canEdit && (
          <Box sx={{ mb: 1.5 }}>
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
          </Box>
        )}

        {/* B1: a failed delete (e.g. the level snapshot failed) must be
            surfaced — the delete is deliberately blocked, not silently skipped. */}
        {deleteHierarchy.isError ? (
          <Alert severity="error" sx={{ mb: 2 }}>
            {extractApiError(deleteHierarchy.error, t("hierarchies.deleteFailed"))}
          </Alert>
        ) : null}

        {/* Single "New" button opens a menu */}
        <Box sx={{ mb: 1.5 }}>
          {canEdit && (
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            endIcon={<ArrowDropDownIcon />}
            onClick={(e) => setNewMenuAnchor(e.currentTarget)}
          >
            {t("hierarchies.new")}
          </Button>
          )}
          <Menu
            anchorEl={newMenuAnchor}
            open={Boolean(newMenuAnchor)}
            onClose={() => setNewMenuAnchor(null)}
          >
            <MenuItem
              onClick={() => {
                setNewMenuAnchor(null);
                openCreateDialog();
              }}
            >
              {t("hierarchies.customHierarchy")}
            </MenuItem>
            <MenuItem
              onClick={() => {
                setNewMenuAnchor(null);
                openGenerateDateDialog();
              }}
            >
              {t("hierarchies.fromDateColumn")}
            </MenuItem>
            <MenuItem
              onClick={() => {
                setNewMenuAnchor(null);
                setDateIntelSelected(new Set());
                setDateIntelGrain("y_m_d");
                setDateIntelCalendarId("");
                dateIntelMut.reset();
                setDateIntelOpen(true);
              }}
            >
              {t("hierarchies.dateIntelligence")}
            </MenuItem>
            <MenuItem
              onClick={() => {
                setNewMenuAnchor(null);
                openGenerateSegmentDialog();
              }}
            >
              {t("hierarchies.fromSegmentColumn")}
            </MenuItem>
          </Menu>
        </Box>

        {/* Hierarchy list */}
        {canEdit && healthQuery.isError ? (
          <Alert severity="warning" sx={{ mb: 1 }}>
            {t("hierarchies.healthLoadFailed")}
          </Alert>
        ) : null}
        {/* Bug-8291: a rejected probe is an access outcome, not a failure, and
            must be stated once at panel level so the metadata-only statuses
            below are never read as a full health verdict. */}
        {memberProbe === "denied" ? (
          <Alert severity="info" sx={{ mb: 1 }}>
            {t("hierarchies.memberProbeDeniedNotice")}
          </Alert>
        ) : null}
        {!canEdit && !working.ready ? (
          <Alert severity={working.loading ? "info" : "warning"}>
            {t(working.loading ? "persona.choicesLoading" : "persona.scopeNotReady")}
          </Alert>
        ) : hierarchies.isError ? (
          <Alert severity="error">
            {extractApiError(hierarchies.error, t("errors.requestFailed"))}
          </Alert>
        ) : hierarchies.isLoading ? (
          <CircularProgress size={20} />
        ) : (hierarchies.data ?? []).length === 0 ? (
          <Typography variant="body2" color="text.secondary" sx={{ py: 1.5 }}>
            {t("hierarchies.none")}
          </Typography>
        ) : (
          <List dense disablePadding>
            {(hierarchies.data ?? []).map((h) => {
              const health = healthById.get(h.id);
              // A backend `ok` only means "healthy" when the member probe ran;
              // otherwise this is a metadata-only (`partial`) verdict.
              const displayStatus = hierarchyDisplayStatus(health, memberProbe);
              const healthLabel = t(
                displayStatus === "partial" && memberProbe === "probed"
                  ? "hierarchies.healthStatus.incomplete"
                  : `hierarchies.healthStatus.${displayStatus}`,
              );
              return (
              // Bug-8291 (a11y): the diagnostics list is a SIBLING of the
              // selectable row, never a descendant. An ARIA button makes its
              // subtree presentational, so nesting the list/listitem alerts
              // inside it flattened every diagnostic into one run-on
              // accessible name and destroyed the structure this panel exists
              // to convey.
              <ListItem
                key={h.id}
                data-search-id={h.id}
                aria-disabled={!availability.allows("hierarchy", h.id)}
                title={availability.reason("hierarchy", h.id)}
                disablePadding
                sx={{
                  display: "block",
                  filter: availability.allows("hierarchy", h.id) ? undefined : "grayscale(1)", opacity: availability.allows("hierarchy", h.id) ? 1 : 0.45,
                  mb: 0.25,
                  "& .row-actions": { display: "none" },
                  "&:hover .row-actions": { display: "flex" },
                  ...(searchFocusId === h.id ? searchHighlightSx : {}),
                }}
              >
              <ListItemButton
                selected={selectedHierarchyId === h.id}
                onClick={() => setSelectedHierarchyId(h.id)}
                sx={{
                  borderRadius: 1,
                  pr: 0.5,
                  alignItems: "flex-start",
                  "&.Mui-selected .row-actions": { display: "flex" },
                }}
              >
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
                    {canEdit && (
                      <Box
                        component="span"
                        role="img"
                        aria-label={healthLabel}
                        sx={{
                          width: 7,
                          height: 7,
                          borderRadius: "50%",
                          flexShrink: 0,
                          mt: "2px",
                          bgcolor: hierarchyStatusColor(displayStatus),
                        }}
                      />
                    )}
                    <Typography variant="body2" fontWeight={500} noWrap sx={{ flex: 1 }}>
                      {h.name}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{
                        px: 0.5,
                        py: 0.125,
                        borderRadius: 0.5,
                        bgcolor: ui.mutedBg,
                        color: ui.muted,
                        fontSize: 10,
                        flexShrink: 0,
                      }}
                    >
                      {codeLabel(t, "hierarchyType", h.type)}
                    </Typography>
                  </Box>
                  {h.level_names && h.level_names.length > 0 ? (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      noWrap
                      sx={{ display: "block", pl: 1.75 }}
                    >
                      {h.level_names.join(" → ")}
                    </Typography>
                  ) : null}
                </Box>
                {canEdit && (
                <Box
                  className="row-actions"
                  sx={{ display: "none", alignItems: "center", flexShrink: 0, ml: 0.5 }}
                >
                  <Tooltip title={t("common.edit")}>
                    <IconButton
                      size="small"
                      aria-label={t("common.edit")}
                      data-testid={`hierarchy-edit-${h.id}`}
                      disabled={!availability.allows("hierarchy", h.id)}
                      onClick={(e) => {
                        e.stopPropagation();
                        openEditHierarchyDialog(h);
                      }}
                    >
                      <EditIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                  <Tooltip title={t("common.delete")}>
                    <IconButton
                      size="small"
                      aria-label={t("common.delete")}
                      data-testid={`hierarchy-delete-${h.id}`}
                      disabled={!availability.allows("hierarchy", h.id)}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleDeleteHierarchy(h);
                      }}
                    >
                      <DeleteIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                </Box>
                )}
              </ListItemButton>
              <HierarchyHealthIssues
                hierarchyName={h.name}
                health={health}
                memberProbe={memberProbe}
              />
              </ListItem>
              );
            })}
          </List>
        )}
      </Box>

      {/* ── Right pane: detail ── */}
      <Box sx={{ flex: 1, pl: 2.5, minWidth: 0 }}>
        {!selectedHierarchyId ? (
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              minHeight: 300,
              textAlign: "center",
            }}
          >
            <AccountTreeOutlinedIcon sx={{ fontSize: 48, mb: 1.5, color: "text.disabled" }} />
            <Typography variant="body1" fontWeight={500} color="text.secondary">
              {t("hierarchies.noSelection")}
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
              {t("hierarchies.noSelectionHelp")}
            </Typography>
          </Box>
        ) : selectedHierarchy.isLoading ? (
          <Box sx={{ display: "flex", justifyContent: "center", pt: 4 }}>
            <CircularProgress size={24} />
          </Box>
        ) : selectedHierarchy.data ? (
          <Box>
            {/* Hierarchy header */}
            <Box sx={{ mb: 2 }}>
              <Typography variant="h6" fontWeight={700}>
                {selectedHierarchy.data.name}
              </Typography>
              {selectedHierarchy.data.description ? (
                <Typography variant="body2" color="text.secondary" sx={{ mt: 0.25 }}>
                  <bdi>{selectedHierarchy.data.description}</bdi>
                </Typography>
              ) : null}
              <Box sx={{ display: "flex", gap: 0.75, mt: 0.75, flexWrap: "wrap" }}>
                <Typography
                  variant="caption"
                  sx={{
                    px: 0.75,
                    py: 0.25,
                    borderRadius: 0.5,
                    bgcolor: ui.mutedBg,
                    color: ui.muted,
                    fontSize: 11,
                  }}
                >
                  {codeLabel(t, "hierarchyType", selectedHierarchy.data.type)}
                </Typography>
                {selectedHierarchy.data.dimension_kind ? (
                  <Typography
                    variant="caption"
                    sx={{
                      px: 0.75,
                      py: 0.25,
                      borderRadius: 0.5,
                      fontSize: 11,
                      bgcolor:
                        selectedHierarchy.data.dimension_kind === "time"
                          ? ui.greenBg
                          : ui.mutedBg,
                      color:
                        selectedHierarchy.data.dimension_kind === "time"
                          ? ui.green
                          : ui.muted,
                    }}
                  >
                    {codeLabel(t, "dimensionKind", selectedHierarchy.data.dimension_kind)} {t("hierarchies.dimensionSuffix")}
                  </Typography>
                ) : null}
                {selectedHierarchy.data.is_default_time ? (
                  <Typography
                    variant="caption"
                    sx={{
                      px: 0.75,
                      py: 0.25,
                      borderRadius: 0.5,
                      fontSize: 11,
                      bgcolor: ui.mutedBg,
                      color: ui.muted,
                    }}
                  >
                    {t("hierarchies.defaultTimeChip")}
                  </Typography>
                ) : null}
                {selectedHierarchy.data.calendar_type ? (
                  <Typography
                    variant="caption"
                    sx={{
                      px: 0.75,
                      py: 0.25,
                      borderRadius: 0.5,
                      fontSize: 11,
                      bgcolor: ui.mutedBg,
                      color: ui.muted,
                    }}
                  >
                    {calendarTypeLabel(t, selectedHierarchy.data.calendar_type)}
                    {selectedHierarchy.data.calendar_type === "fiscal" &&
                      selectedHierarchy.data.fiscal_year_start_month
                      ? ` (${t(MONTH_NAMES[selectedHierarchy.data.fiscal_year_start_month - 1])})`
                      : ""}
                  </Typography>
                ) : null}
              </Box>
            </Box>

            <HierarchyTreePreview
              key={`${projectId}-${modelId}-${selectedHierarchyId}`}
              projectId={projectId!}
              modelId={modelId!}
              hierarchyId={selectedHierarchyId}
            />

            <Divider sx={{ my: 2.5 }} />

            {/* Calendar type info for time hierarchies */}
            {isTimeHierarchy && selectedHierarchy.data.calendar_type ? (
              <Alert severity="info" sx={{ mb: 2 }}>
                {t("hierarchies.calendarTypeAlertPrefix")}{" "}
                <strong>{calendarTypeLabel(t, selectedHierarchy.data.calendar_type)}</strong>
                {selectedHierarchy.data.calendar_type === "fiscal" &&
                  selectedHierarchy.data.fiscal_year_start_month
                  ? t("hierarchies.fiscalStartInfo", { month: t(MONTH_NAMES[selectedHierarchy.data.fiscal_year_start_month - 1]) })
                  : ""}
                {t("hierarchies.calendarTypeAlertSuffix")}
              </Alert>
            ) : isTimeHierarchy ? (
              <Alert severity="info" sx={{ mb: 2 }}>
                {t("hierarchies.noCalendarType")}
              </Alert>
            ) : null}

            <Divider sx={{ mb: 2.5 }} />

            {/* ── Section 1: Drill path ── */}
            <Box sx={{ mb: 3 }}>
              {deleteLevel.isError ? (
                <Alert severity="error" sx={{ mb: 2 }}>
                  {extractApiError(deleteLevel.error, t("hierarchies.deleteLevelFailed"))}
                </Alert>
              ) : null}
              <Box sx={{ display: "flex", alignItems: "flex-start", mb: 1 }}>
                <Box sx={{ flex: 1 }}>
                  <Typography variant="subtitle2" fontWeight={700}>
                    {t("hierarchies.drillPath")}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    {t("hierarchies.drillPathHelp")}
                  </Typography>
                </Box>
                {canEdit && (
                <Button size="small" startIcon={<AddIcon />} onClick={openAddLevelDialog} sx={{ ml: 1, flexShrink: 0 }}>
                  {t("hierarchies.addLevel")}
                </Button>
                )}
              </Box>

              {sortedLevels.length > 0 ? (
                <>
                  <Box
                    display="flex"
                    alignItems="center"
                    flexWrap="wrap"
                    gap={0.5}
                    mb={1}
                    px={1}
                    py={0.75}
                    sx={{ bgcolor: ui.tableHeaderBg, borderRadius: 1 }}
                  >
                    {sortedLevels.map((lvl, idx, arr) => (
                      <Box key={lvl.id} display="flex" alignItems="center">
                        <Chip
                          label={lvl.time_unit ? `${lvl.name} (${codeLabel(t, "timeUnit", lvl.time_unit)})` : lvl.name}
                          size="small"
                          sx={{
                            bgcolor: lvl.time_unit ? ui.greenBg : ui.mutedBg,
                            color: lvl.time_unit ? ui.green : ui.muted,
                            fontWeight: 500,
                          }}
                        />
                        {idx < arr.length - 1 ? (
                          <ChevronRightIcon
                            fontSize="small"
                            sx={{ color: "text.secondary", mx: 0.25 }}
                          />
                        ) : null}
                      </Box>
                    ))}
                  </Box>

                  <TableContainer component={Paper} variant="outlined">
                    <Table size="small">
                      <TableHead>
                        <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                          <TableCell><strong>{t("hierarchies.colRank")}</strong></TableCell>
                          <TableCell><strong>{t("hierarchies.colName")}</strong></TableCell>
                          <TableCell><strong>{t("hierarchies.colKeyAttribute")}</strong></TableCell>
                          <TableCell><strong>{t("hierarchies.colTimeUnit")}</strong></TableCell>
                          <TableCell><strong>{t("hierarchies.colAllowedCalcs")}</strong></TableCell>
                          <TableCell />
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {sortedLevels.map((lvl, idx, arr) => (
                          <TableRow key={lvl.id} aria-disabled={!availability.allows("hierarchy_level", lvl.id)} title={availability.reason("hierarchy_level", lvl.id)} sx={{ filter: availability.allows("hierarchy_level", lvl.id) ? undefined : "grayscale(1)", opacity: availability.allows("hierarchy_level", lvl.id) ? 1 : 0.45 }}>
                            <TableCell>{lvl.ordinal}</TableCell>
                            <TableCell>{lvl.name}</TableCell>
                            <TableCell>
                              <Typography
                                variant="caption"
                                sx={{
                                  fontFamily: "monospace",
                                  fontSize: 11,
                                  color:
                                    lvl.key_attribute?.source === "user_defined_attribute"
                                      ? ui.purple
                                      : ui.muted,
                                }}
                              >
                                {lvl.key_attribute
                                  ? `${lvl.key_attribute.table_name}.${lvl.key_attribute.name}`
                                  : "—"}
                              </Typography>
                            </TableCell>
                            <TableCell>
                              {lvl.time_unit ? (
                                <Typography
                                  variant="caption"
                                  sx={{
                                    px: 0.5,
                                    py: 0.125,
                                    borderRadius: 0.5,
                                    bgcolor: ui.greenBg,
                                    color: ui.green,
                                    fontWeight: 500,
                                    fontSize: 11,
                                  }}
                                >
                                  {codeLabel(t, "timeUnit", lvl.time_unit)}
                                </Typography>
                              ) : (
                                <Typography variant="caption" color="text.secondary">—</Typography>
                              )}
                            </TableCell>
                            <TableCell>
                              {lvl.allowed_time_calcs && lvl.allowed_time_calcs.length > 0 ? (
                                <Box display="flex" flexWrap="wrap" gap={0.25}>
                                  {lvl.allowed_time_calcs.map((c) => (
                                    <Typography
                                      key={c}
                                      variant="caption"
                                      sx={{
                                        px: 0.5,
                                        py: 0.125,
                                        borderRadius: 0.5,
                                        bgcolor: ui.mutedBg,
                                        color: ui.muted,
                                        fontSize: 10,
                                      }}
                                    >
                                      {codeLabel(t, "timeCalc", c)}
                                    </Typography>
                                  ))}
                                </Box>
                              ) : (
                                <Typography variant="caption" color="text.secondary">—</Typography>
                              )}
                            </TableCell>
                            <TableCell align="right">
                              {canEdit && (
                              <>
                              <Tooltip title={t("hierarchies.moveUp")}>
                                <span>
                                  <IconButton
                                    size="small"
                                    onClick={() => moveLevel(lvl.id, -1)}
                                    disabled={idx === 0 || reorderLevels.isPending || !arr.every((level) => availability.allows("hierarchy_level", level.id))}
                                  >
                                    <ArrowUpwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                              <Tooltip title={t("hierarchies.moveDown")}>
                                <span>
                                  <IconButton
                                    size="small"
                                    onClick={() => moveLevel(lvl.id, 1)}
                                    disabled={idx === arr.length - 1 || reorderLevels.isPending || !arr.every((level) => availability.allows("hierarchy_level", level.id))}
                                  >
                                    <ArrowDownwardIcon fontSize="small" />
                                  </IconButton>
                                </span>
                              </Tooltip>
                              <Tooltip title={t("hierarchies.editLevel")}>
                                <IconButton size="small" disabled={!lvl.key_attribute || availability.scoped || !availability.allows("hierarchy_level", lvl.id)} onClick={() => openEditLevelDialog(lvl)}>
                                  <EditIcon fontSize="small" />
                                </IconButton>
                              </Tooltip>
                              <Tooltip title={t("hierarchies.deleteLevel")}>
                                <IconButton
                                  size="small"
                                  disabled={!availability.allows("hierarchy_level", lvl.id)}
                                  onClick={() => handleDeleteLevel(lvl.id, lvl.name)}
                                >
                                  <DeleteIcon fontSize="small" />
                                </IconButton>
                              </Tooltip>
                              </>
                              )}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </TableContainer>
                </>
              ) : (
                <Typography variant="body2" color="text.secondary" sx={{ py: 1 }}>
                  {t("hierarchies.noLevels")}
                </Typography>
              )}
            </Box>

            <Divider sx={{ mb: 2.5 }} />


          </Box>
        ) : (
          <Alert severity="warning">{t("hierarchies.loadError")}</Alert>
        )}
      </Box>

      {/* ── Dialogs (all unchanged) ── */}

      <Dialog open={dateDialogOpen} onClose={() => setDateDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("hierarchies.generateDateTitle")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <TextField
            label={t("hierarchies.nameLabel")}
            fullWidth
            margin="normal"
            value={dateHierarchyName}
            onChange={(e) => setDateHierarchyName(e.target.value)}
            autoFocus
          />
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.templateLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.templateLabel") }}
              value={dateUsesIsoWeeks ? "y_w_d" : dateTemplate}
              label={t("hierarchies.templateLabel")}
              disabled={dateUsesIsoWeeks}
              onChange={(e) => setDateTemplate(e.target.value as HierarchyGenerateDateRequest["template"])}
            >
              {dateUsesIsoWeeks ? (
                <MenuItem value="y_w_d">{t("hierarchies.grainIsoYearWeekDay")}</MenuItem>
              ) : Object.entries(DATE_TEMPLATES).map(([template, label]) => (
                <MenuItem key={template} value={template}>{t(label)}</MenuItem>
              ))}
            </Select>
            <FormHelperText>{t(dateUsesIsoWeeks ? "hierarchies.isoTemplateHelp" : "hierarchies.dateTemplateHelp")}</FormHelperText>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.sourceTableLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.sourceTableLabel") }}
              value={dateSourceTableId}
              label={t("hierarchies.sourceTableLabel")}
              onChange={(e) => {
                setDateSourceTableId(e.target.value);
                setDateSourceAttributeId("");
                setDateCalendarType("");
              }}
            >
              {(allTables.data ?? []).map((t) => (
                <MenuItem key={t.id} value={t.id} disabled={!availability.allows("table", t.id, true)}>
                  {t.alias || t.display_name} ({t.physical_name})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!dateSourceTableId}>
            <InputLabel>{t("hierarchies.sourceAttributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.sourceAttributeLabel") }}
              value={dateSourceAttributeId}
              label={t("hierarchies.sourceAttributeLabel")}
              onChange={(e) => setDateSourceAttributeId(e.target.value)}
            >
              {(dateTableAttributes.data ?? []).map((a) => (
                <MenuItem key={a.id} value={a.id} disabled={!availability.allows(a.is_user_defined ? "user_defined_attribute" : "column", a.id)}>
                  {a.is_user_defined ? `${t("hierarchies.computedPrefix")}${a.name}` : a.name} ({a.data_type})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.calendarTypeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.calendarTypeLabel") }}
              value={dateCalendarType}
              label={t("hierarchies.calendarTypeLabel")}
              onChange={(e) =>
                setDateCalendarType(e.target.value as CalendarType | "")
              }
            >
              <MenuItem value="">{t("common.unspecified")}</MenuItem>
              {dateCalendarTypes.map(({ calendar_type }) => (
                <MenuItem key={calendar_type} value={calendar_type}>
                  {calendarTypeLabel(t, calendar_type)}
                </MenuItem>
              ))}
            </Select>
            <FormHelperText>
              {t(dateCalendarTypesQuery.isError ? "calendar.typesLoadFailed" : "hierarchies.expressionCalendarHelp")}
            </FormHelperText>
          </FormControl>
          {dateCalendarType === "fiscal" && (
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("hierarchies.fiscalYearStartLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("hierarchies.fiscalYearStartLabel") }}
                value={dateFiscalStartMonth}
                label={t("hierarchies.fiscalYearStartLabel")}
                onChange={(e) =>
                  setDateFiscalStartMonth(e.target.value as number)
                }
              >
                {MONTH_NAMES.map((name, idx) => (
                  <MenuItem key={idx + 1} value={idx + 1}>
                    {t(name)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          )}
          <TextField
            label={t("hierarchies.descriptionLabel")}
            fullWidth
            margin="normal"
            value={dateHierarchyDescription}
            onChange={(e) => setDateHierarchyDescription(e.target.value)}
          />
          {generateDateHierarchy.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(generateDateHierarchy.error, t("hierarchies.generateDateFailed"))}
            </Alert>
          ) : null}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDateDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => generateDateHierarchy.mutate()}
            disabled={availability.scoped || !dateHierarchyName.trim() || !dateSourceAttributeId ||
              (dateCalendarType !== "" && !dateCalendarTypes.some((type) => type.calendar_type === dateCalendarType)) ||
              generateDateHierarchy.isPending}
          >
            {generateDateHierarchy.isPending ? <CircularProgress size={18} /> : t("hierarchies.generate")}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={segmentDialogOpen} onClose={() => setSegmentDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("hierarchies.generateSegmentTitle")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <TextField
            label={t("hierarchies.nameLabel")}
            fullWidth
            margin="normal"
            value={segmentHierarchyName}
            onChange={(e) => setSegmentHierarchyName(e.target.value)}
            autoFocus
          />
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.sourceTableLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.sourceTableLabel") }}
              value={segmentSourceTableId}
              label={t("hierarchies.sourceTableLabel")}
              onChange={(e) => {
                setSegmentSourceTableId(e.target.value);
                setSegmentSourceAttributeId("");
              }}
            >
              {(allTables.data ?? []).map((t) => (
                <MenuItem key={t.id} value={t.id} disabled={!availability.allows("table", t.id, true)}>
                  {t.alias || t.display_name} ({t.physical_name})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!segmentSourceTableId}>
            <InputLabel>{t("hierarchies.sourceAttributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.sourceAttributeLabel") }}
              value={segmentSourceAttributeId}
              label={t("hierarchies.sourceAttributeLabel")}
              onChange={(e) => setSegmentSourceAttributeId(e.target.value)}
            >
              {(segmentTableAttributes.data ?? []).map((a) => (
                <MenuItem key={a.id} value={a.id} disabled={!availability.allows(a.is_user_defined ? "user_defined_attribute" : "column", a.id)}>
                  {a.is_user_defined ? `${t("hierarchies.computedPrefix")}${a.name}` : a.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.modeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.modeLabel") }}
              value={segmentMode}
              label={t("hierarchies.modeLabel")}
              onChange={(e) => setSegmentMode(e.target.value as HierarchyGenerateSegmentRequest["mode"])}
            >
              <MenuItem value="delimiter">{t("hierarchies.modeDelimiter")}</MenuItem>
              <MenuItem value="positional">{t("hierarchies.modePositional")}</MenuItem>
            </Select>
          </FormControl>
          {segmentMode === "delimiter" ? (
            <>
              <TextField
                label={t("hierarchies.delimiterLabel")}
                fullWidth
                margin="normal"
                value={segmentDelimiter}
                onChange={(e) => setSegmentDelimiter(e.target.value)}
              />
              <TextField
                label={t("hierarchies.levelNamesLabel")}
                fullWidth
                margin="normal"
                value={segmentLevelNames}
                onChange={(e) => setSegmentLevelNames(e.target.value)}
                helperText={t("hierarchies.levelNamesExample")}
              />
            </>
          ) : (
            <TextField
              label={t("hierarchies.segmentsLabel")}
              fullWidth
              margin="normal"
              value={segmentPositions}
              onChange={(e) => setSegmentPositions(e.target.value)}
              multiline
              minRows={4}
              helperText={t("hierarchies.segmentsExample")}
            />
          )}
          <TextField
            label={t("hierarchies.descriptionLabel")}
            fullWidth
            margin="normal"
            value={segmentHierarchyDescription}
            onChange={(e) => setSegmentHierarchyDescription(e.target.value)}
          />
          {generateSegmentHierarchy.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(generateSegmentHierarchy.error, t("hierarchies.generateSegmentFailed"))}
            </Alert>
          ) : null}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setSegmentDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => generateSegmentHierarchy.mutate()}
            disabled={availability.scoped || !segmentHierarchyName.trim() || !segmentSourceAttributeId || generateSegmentHierarchy.isPending}
          >
            {generateSegmentHierarchy.isPending ? <CircularProgress size={18} /> : t("hierarchies.generate")}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={createDialogOpen} onClose={closeHierarchyDialog} maxWidth="sm" fullWidth>
        <DialogTitle>{editingHierarchyId ? t("hierarchies.editTitle") : t("hierarchies.addTitle")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <TextField
            label={t("hierarchies.nameLabel")}
            fullWidth
            margin="normal"
            value={newHierarchyName}
            onChange={(e) => setNewHierarchyName(e.target.value)}
            autoFocus
          />
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.typeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.typeLabel") }}
              value={newHierarchyType}
              label={t("hierarchies.typeLabel")}
              onChange={(e) => setNewHierarchyType(e.target.value as HierarchyCreate["type"])}
            >
              {HIERARCHY_TYPES.map((v) => (
                <MenuItem key={v} value={v}>
                  {codeLabel(t, "hierarchyType", v)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.dimensionKindLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.dimensionKindLabel") }}
              value={newHierarchyDimensionKind}
              label={t("hierarchies.dimensionKindLabel")}
              onChange={(e) =>
                setNewHierarchyDimensionKind(e.target.value as HierarchyDimensionKind | "")
              }
            >
              <MenuItem value="">{t("common.unspecified")}</MenuItem>
              {DIMENSION_KINDS.map((v) => (
                <MenuItem key={v} value={v}>
                  {codeLabel(t, "dimensionKind", v)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          {(newHierarchyDimensionKind === "time" || newHierarchyType === "date_embedded") && (
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("hierarchies.calendarTypeLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("hierarchies.calendarTypeLabel") }}
                value={newCalendarType}
                label={t("hierarchies.calendarTypeLabel")}
                onChange={(e) =>
                  setNewCalendarType(e.target.value as CalendarType | "")
                }
              >
                <MenuItem value="">{t("common.unspecified")}</MenuItem>
                {metadataTypeUnavailable && (
                  <MenuItem value={newCalendarType} disabled>{calendarTypeLabel(t, newCalendarType)}</MenuItem>
                )}
                {metadataCalendarTypes.map((v) => (
                  <MenuItem key={v} value={v}>
                    {calendarTypeLabel(t, v)}
                  </MenuItem>
                ))}
              </Select>
              {metadataCalendarTypesQueries.some((query) => query.isError) && (
                <FormHelperText>{t("calendar.typesLoadFailed")}</FormHelperText>
              )}
            </FormControl>
          )}
          {newCalendarType === "fiscal" && (
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("hierarchies.fiscalYearStartLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("hierarchies.fiscalYearStartLabel") }}
                value={newFiscalStartMonth}
                label={t("hierarchies.fiscalYearStartLabel")}
                onChange={(e) =>
                  setNewFiscalStartMonth(e.target.value as number)
                }
              >
                {MONTH_NAMES.map((name, idx) => (
                  <MenuItem key={idx + 1} value={idx + 1}>
                    {t(name)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          )}
          {isTimeKindDraft && (
            <FormControl fullWidth margin="dense">
              <FormControlLabel
                control={
                  <Checkbox
                    checked={newIsDefaultTime}
                    onChange={(e) => setNewIsDefaultTime(e.target.checked)}
                  />
                }
                label={t("hierarchies.defaultTimeLabel")}
              />
              <FormHelperText>{t("hierarchies.defaultTimeHelp")}</FormHelperText>
            </FormControl>
          )}
          {declaresPeriodDate && (
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("hierarchies.periodDateLabel")}</InputLabel>
              <Select
                value={shownDateDimensionId}
                label={t("hierarchies.periodDateLabel")}
                onChange={(e) => setNewDateDimensionId(e.target.value)}
                SelectDisplayProps={{ "aria-label": t("hierarchies.periodDateLabel") }}
              >
                <MenuItem value="">{t("common.none")}</MenuItem>
                {timeDimensions.map((d) => (
                  <MenuItem key={d.id} value={d.id} disabled={!availability.allows("dimension", d.id)}>
                    {d.display_name || d.name}
                  </MenuItem>
                ))}
              </Select>
              <FormHelperText>{t("hierarchies.periodDateHelp")}</FormHelperText>
            </FormControl>
          )}
          <TextField
            label={t("hierarchies.descriptionLabel")}
            fullWidth
            margin="normal"
            value={newHierarchyDescription}
            onChange={(e) => setNewHierarchyDescription(e.target.value)}
          />
          {createHierarchy.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(createHierarchy.error, t("hierarchies.createFailed"))}
            </Alert>
          ) : null}
          {updateHierarchy.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(updateHierarchy.error, t("hierarchies.updateFailed"))}
            </Alert>
          ) : null}
        </DialogContent>
        <DialogActions>
          <Button onClick={closeHierarchyDialog}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => (editingHierarchyId ? updateHierarchy.mutate() : createHierarchy.mutate())}
            disabled={
              !newHierarchyName.trim() ||
              (metadataTypeUnavailable && (
                !editingHierarchyId ||
                newCalendarType !== editingHierarchy?.calendar_type ||
                !sameDateConfig(loadedDateConfig, newDateConfig)
              )) ||
              createHierarchy.isPending ||
              updateHierarchy.isPending
            }
          >
            {createHierarchy.isPending || updateHierarchy.isPending ? (
              <CircularProgress size={18} />
            ) : editingHierarchyId ? (
              t("common.save")
            ) : (
              t("common.add")
            )}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={levelDialogOpen} onClose={() => setLevelDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{editingLevelId ? t("hierarchies.editLevelTitle") : t("hierarchies.addLevelTitle")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <TextField
            label={t("hierarchies.levelNameLabel")}
            fullWidth
            margin="normal"
            value={levelName}
            onChange={(e) => setLevelName(e.target.value)}
            autoFocus
          />
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.tableLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.tableLabel") }}
              value={levelTableId}
              label={t("hierarchies.tableLabel")}
              onChange={(e) => {
                setLevelTableId(e.target.value);
                setLevelKeyAttributeId("");
                setLevelDisplayAttributeId("");
                setLevelComparisonAttribute(null);
                setLevelKeyEncoding("");
              }}
            >
              {(allTables.data ?? []).map((t) => (
                <MenuItem key={t.id} value={t.id} disabled={!availability.allows("table", t.id, true)}>
                  {t.alias || t.display_name} ({t.physical_name})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!levelTableId}>
            <InputLabel>{t("hierarchies.keyAttributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.keyAttributeLabel") }}
              value={levelKeyAttributeId}
              label={t("hierarchies.keyAttributeLabel")}
              onChange={(e) => {
                setLevelKeyAttributeId(e.target.value);
                setLevelKeyEncoding("");
              }}
            >
              {(levelTableAttributes.data ?? []).map((a) => (
                <MenuItem key={a.id} value={a.id} disabled={!availability.allows(a.is_user_defined ? "user_defined_attribute" : "column", a.id)}>
                  {a.is_user_defined ? `${t("hierarchies.computedPrefix")}${a.name}` : a.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!levelTableId}>
            <InputLabel>{t("hierarchies.displayAttributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.displayAttributeLabel") }}
              value={levelDisplayAttributeId}
              label={t("hierarchies.displayAttributeLabel")}
              onChange={(e) => {
                setLevelDisplayAttributeId(e.target.value);
                if (e.target.value === levelComparisonAttribute?.id) setLevelComparisonAttribute(null);
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {(levelTableAttributes.data ?? []).map((a) => (
                <MenuItem key={a.id} value={a.id} disabled={levelPreservedAttributes?.some((p) => p.attribute_id === a.id) || !availability.allows(a.is_user_defined ? "user_defined_attribute" : "column", a.id)}>
                  {a.is_user_defined ? `${t("hierarchies.computedPrefix")}${a.name}` : a.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!levelTableId}>
            <InputLabel>{t("hierarchies.comparisonAttributeLabel")}</InputLabel>
            <Select
              value={levelComparisonAttribute?.id ?? ""}
              label={t("hierarchies.comparisonAttributeLabel")}
              SelectDisplayProps={{ "aria-label": t("hierarchies.comparisonAttributeLabel") }}
              onChange={(e) => {
                if (!e.target.value) {
                  setLevelComparisonAttribute(null);
                  return;
                }
                const attribute = comparisonAttributes.find((a) => a.id === e.target.value);
                if (!attribute) return;
                setLevelComparisonAttribute({
                  id: attribute.id,
                  source: attributeSourceForSelection(attribute.is_user_defined),
                  name: attribute.name,
                });
                if (attribute.id === levelDisplayAttributeId) setLevelDisplayAttributeId("");
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {levelComparisonAttribute && !comparisonAttributes.some((a) => a.id === levelComparisonAttribute.id) && (
                <MenuItem value={levelComparisonAttribute.id} disabled>
                  {levelComparisonAttribute.source === "user_defined_attribute"
                    ? `${t("hierarchies.computedPrefix")}${levelComparisonAttribute.name}`
                    : levelComparisonAttribute.name}
                </MenuItem>
              )}
              {comparisonAttributes.map((a) => (
                <MenuItem key={a.id} value={a.id} disabled={levelPreservedAttributes?.some((p) => p.attribute_id === a.id) || !availability.allows(a.is_user_defined ? "user_defined_attribute" : "column", a.id)}>
                  {a.is_user_defined ? `${t("hierarchies.computedPrefix")}${a.name}` : a.name}
                </MenuItem>
              ))}
            </Select>
            <FormHelperText>{t("hierarchies.comparisonAttributeHelp")}</FormHelperText>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.timeUnitLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.timeUnitLabel") }}
              value={levelTimeUnit}
              label={t("hierarchies.timeUnitLabel")}
              onChange={(e) => {
                setLevelTimeUnit(e.target.value as HierarchyTimeUnit | "");
                setLevelKeyEncoding("");
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {TIME_UNITS.map((v) => (
                <MenuItem key={v} value={v}>
                  {codeLabel(t, "timeUnit", v)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          {levelKeyEncodings.length > 0 && (
            <FormControl fullWidth margin="dense">
              <InputLabel>{t("hierarchies.keyEncodingLabel")}</InputLabel>
              <Select
                value={levelKeyEncoding}
                label={t("hierarchies.keyEncodingLabel")}
                onChange={(e) => setLevelKeyEncoding(e.target.value as HierarchyKeyEncoding | "")}
                SelectDisplayProps={{ "aria-label": t("hierarchies.keyEncodingLabel") }}
              >
                <MenuItem value="">{t("hierarchies.keyEncodingUndeclared")}</MenuItem>
                {levelKeyEncodings.map((e) => (
                  <MenuItem key={e.id} value={e.id}>
                    {t(`hierarchies.keyEncoding.${e.id}`)}
                  </MenuItem>
                ))}
              </Select>
              <FormHelperText>{t("hierarchies.keyEncodingHelp")}</FormHelperText>
            </FormControl>
          )}
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("hierarchies.allowedCalcsLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("hierarchies.allowedCalcsLabel") }}
              multiple
              value={levelAllowedCalcs}
              label={t("hierarchies.allowedCalcsLabel")}
              onChange={(e) => {
                const v = e.target.value;
                setLevelAllowedCalcs(
                  (typeof v === "string" ? v.split(",") : v) as HierarchyTimeCalc[],
                );
              }}
              renderValue={(selected) => (
                <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
                  {(selected as HierarchyTimeCalc[]).map((value) => (
                    <Chip
                      key={value}
                      label={codeLabel(t, "timeCalc", value)}
                      size="small"
                      sx={{ bgcolor: ui.mutedBg, color: ui.muted }}
                    />
                  ))}
                </Box>
              )}
            >
              {TIME_CALCS.map((v) => (
                <MenuItem key={v} value={v}>
                  {codeLabel(t, "timeCalc", v)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          {createLevel.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(createLevel.error, t("hierarchies.createLevelFailed"))}
            </Alert>
          ) : null}
          {updateLevel.isError ? (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(updateLevel.error, t("hierarchies.updateLevelFailed"))}
            </Alert>
          ) : null}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setLevelDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => (editingLevelId ? updateLevel.mutate() : createLevel.mutate())}
            disabled={
              !levelName.trim() ||
              !levelKeyAttributeId ||
              createLevel.isPending ||
              updateLevel.isPending
            }
          >
            {createLevel.isPending || updateLevel.isPending ? (
              <CircularProgress size={18} />
            ) : editingLevelId ? (
              t("common.save")
            ) : (
              t("common.add")
            )}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Date Intelligence Dialog */}
      <Dialog
        open={dateIntelOpen}
        onClose={() => setDateIntelOpen(false)}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>{t("hierarchies.dateIntelligence")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          <Typography variant="body2" color="text.secondary" mb={2}>
            {t("hierarchies.dateIntelligenceDesc")}
          </Typography>

          {dateIntelCols.isLoading && <CircularProgress size={20} />}

          {(dateIntelCols.data ?? []).length > 0 && (
            <Box display="flex" gap={1} mb={1}>
              <Button
                size="small"
                onClick={() =>
                  setDateIntelSelected(
                    new Set((dateIntelCols.data ?? []).map((c) => c.column_id)),
                  )
                }
              >
                {t("hierarchies.selectAll")}
              </Button>
              <Button size="small" onClick={() => setDateIntelSelected(new Set())}>
                {t("hierarchies.deselectAll")}
              </Button>
            </Box>
          )}

          {(dateIntelCols.data ?? []).length === 0 && !dateIntelCols.isLoading && (
            <Alert severity="info">
              {t("hierarchies.allDateColumnsCovered")}
            </Alert>
          )}

          {(dateIntelCols.data ?? []).map((col) => (
            <FormControlLabel
              key={col.column_id}
              control={
                <Checkbox
                  checked={dateIntelSelected.has(col.column_id)}
                  onChange={(_, checked) => {
                    setDateIntelSelected((prev) => {
                      const next = new Set(prev);
                      if (checked) next.add(col.column_id);
                      else next.delete(col.column_id);
                      return next;
                    });
                  }}
                />
              }
              label={
                <Box>
                  <Typography
                    variant="body2"
                    fontWeight={500}
                    sx={col.is_uda ? { fontStyle: "italic", color: "secondary.main" } : undefined}
                  >
                    {col.is_uda ? `${t("hierarchies.computedPrefix")}` : ""}{col.column_name}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    {col.table_alias} ({col.data_type}){col.is_uda ? ` ${t("hierarchies.computedSuffix")}` : ""}
                  </Typography>
                </Box>
              }
              sx={{ display: "flex", mb: 0.5 }}
            />
          ))}

          {(dateIntelCols.data ?? []).length > 0 && (
            <>
              <FormControl fullWidth margin="normal" size="small">
                <InputLabel id="date-intelligence-calendar-label">{t("hierarchies.calendarTableLabel")}</InputLabel>
                <Select inputProps={{ "aria-label": t("hierarchies.calendarTableLabel") }}
                  labelId="date-intelligence-calendar-label"
                  label={t("hierarchies.calendarTableLabel")}
                  value={dateIntelCalendarId}
                  onChange={(e) => setDateIntelCalendarId(e.target.value)}
                >
                  {calendarModelTables.length === 0 && (
                    <MenuItem value="" disabled>
                      {t("hierarchies.noCalendarTables")}
                    </MenuItem>
                  )}
                  {calendarModelTables.map((t) => (
                    <MenuItem key={t.id} value={t.id} disabled={!availability.allows("table", t.id, true)}>
                      {t.display_name} ({t.alias})
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
              {dateIntelCalendar && !dateIntelCalendar.calendar_table_id && (
                <FormControl fullWidth margin="normal" size="small">
                  <InputLabel>{t("hierarchies.grainLabel")}</InputLabel>
                  <Select inputProps={{ "aria-label": t("hierarchies.grainLabel") }}
                    label={t("hierarchies.grainLabel")}
                    value={dateIntelGrain}
                    onChange={(e) => setDateIntelGrain(e.target.value)}
                  >
                    {Object.entries(DATE_TEMPLATES).map(([template, label]) => (
                      <MenuItem key={template} value={template}>{t(label)}</MenuItem>
                    ))}
                  </Select>
                </FormControl>
              )}
            </>
          )}
          {dateIntelMut.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(dateIntelMut.error, t("hierarchies.createDateFailed"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDateIntelOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            disabled={
              dateIntelSelected.size === 0 ||
              !dateIntelCalendarId ||
              dateIntelMut.isPending
            }
            onClick={() => dateIntelMut.mutate()}
          >
            {dateIntelMut.isPending ? <CircularProgress size={16} /> : t("hierarchies.setUpSelected")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
