/**
 * CalendarTableDialog — Phase RA-1+ multi-calendar manager.
 *
 * A source can carry zero or many calendar tables; each one is registered
 * as a CalendarTable row and surfaces in the model as a ModelTable alias.
 * The modeller explicitly generates or binds a named calendar, then chooses
 * its use through date association or hierarchy setup.
 *
 * The "Current" tab lists every calendar registered on the source.
 * Auto-create / Get script / Bind existing each provision an additional
 * calendar plus its companion alias.
 */
import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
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
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTargetAvailability } from "../api/hooks";
import { calendarApi } from "../api/client";
import { useT } from "../i18n";
import type { CalendarAutoCreateRequest, CalendarBindRequest, CalendarMappingKey, CalendarTable } from "../api/types";
import { recordCreate, recordDelete } from "./Builder/emitDrawerHistory";
import { captureHistoryVisit } from "./Builder/useHistoryVisit";
import { ConfirmDialog } from "./Confirm";
import { calendarTypeLabel, calendarTypesQuery } from "./calendarOptions";

type Flow = "view" | "auto-create" | "script" | "bind";
type RebuildConfirmation =
  | { flow: "auto-create"; body: CalendarAutoCreateRequest; tableName: string }
  | { flow: "bind"; body: CalendarBindRequest; tableName: string };
// Bug-13236 (owner 2026-11-07): the source refused to drop the existing table;
// Generate asks for a new name, defaulting to the suggested <table>_<4 hex>.
type RenamePrompt = { body: CalendarAutoCreateRequest; tableName: string; name: string };
const BIND_COLUMN_LABELS: Array<{ key: CalendarMappingKey; labelKey: string }> = [
  { key: "date_column", labelKey: "calendar.dateColumn" },
  { key: "year_column", labelKey: "calendar.yearColumn" },
  { key: "half_column", labelKey: "calendar.halfColumn" },
  { key: "quarter_column", labelKey: "calendar.quarterColumn" },
  { key: "month_column", labelKey: "calendar.monthColumn" },
  { key: "week_column", labelKey: "calendar.weekColumn" },
  { key: "day_column", labelKey: "calendar.dayColumn" },
];

function bindColumnPayload(columns: Partial<Record<CalendarMappingKey, string>>) {
  const payload: Partial<Record<CalendarMappingKey, string>> = {};
  for (const field of BIND_COLUMN_LABELS) {
    const value = columns[field.key]?.trim();
    if (value) payload[field.key] = value;
  }
  return payload;
}

function extractError(err: unknown, t: (key: string) => string): { message: string; ddl?: string } {
  if (!err) return { message: t("calendarTable.operationFailed") };
  const anyErr = err as {
    response?: { data?: { detail?: string | { message?: string; ddl?: string } } };
    message?: string;
  };
  const detail = anyErr.response?.data?.detail;
  if (typeof detail === "string") return { message: detail };
  if (detail && typeof detail === "object") {
    return {
      message: detail.message || t("calendarTable.operationFailed"),
      ddl: detail.ddl,
    };
  }
  return { message: anyErr.message || t("calendarTable.operationFailed") };
}

function calendarToBindPayload(calendar: CalendarTable, sourceId: string): Record<string, unknown> {
  return {
    __source_id: sourceId,
    table_name: calendar.table_name,
    dialect: calendar.dialect,
    calendar_type: calendar.calendar_type,
    retail_week_pattern: calendar.retail_week_pattern,
    fiscal_year_start_month: calendar.fiscal_year_start_month,
    date_column: calendar.date_column,
    year_column: calendar.year_column,
    half_column: calendar.half_column,
    quarter_column: calendar.quarter_column,
    month_column: calendar.month_column,
    week_column: calendar.week_column,
    day_column: calendar.day_column,
    ...(calendar.year_caption_column ? { year_caption_column: calendar.year_caption_column } : {}),
  };
}

interface Props {
  open: boolean;
  onClose: () => void;
  projectId: string;
  modelId: string;
  sourceId: string;
  dialect: string;
}

export default function CalendarTableDialog({
  open,
  onClose,
  projectId,
  modelId,
  sourceId,
  dialect,
}: Props) {
  const t = useT();
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const [flow, setFlow] = useState<Flow>("view");
  const [tableName, setTableName] = useState("calendar");
  const [aliasName, setAliasName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [editedStartDate, setStartDate] = useState<string | null>(null);
  const [editedEndDate, setEndDate] = useState<string | null>(null);
  const [pickedType, setCalendarType] = useState("");
  const [fiscalStartMonth, setFiscalStartMonth] = useState(4);
  const [retailPattern, setRetailPattern] = useState("");
  const [extensionCalendar, setExtensionCalendar] = useState<CalendarTable | null>(null);
  const [scriptOutput, setScriptOutput] = useState<string | null>(null);
  const [autoCreatedAliases, setAutoCreatedAliases] = useState<string[]>([]);
  const [calendarWarnings, setCalendarWarnings] = useState<string[]>([]);
  const [bindColumns, setBindColumns] =
    useState<Partial<Record<CalendarMappingKey, string>>>({});
  const [yearCaptionColumn, setYearCaptionColumn] = useState("");
  const [rebuildConfirmation, setRebuildConfirmation] = useState<RebuildConfirmation | null>(null);
  const [renamePrompt, setRenamePrompt] = useState<RenamePrompt | null>(null);

  const [pendingDelete, setPendingDelete] = useState<CalendarTable | null>(null);

  useEffect(() => {
    setPendingDelete(null);
    setRebuildConfirmation(null);
    setRenamePrompt(null);
    setExtensionCalendar(null);
    setRetailPattern("");
  }, [open, projectId, modelId, sourceId]);

  function requestRebuildConfirmation(
    error: unknown, operation: Omit<Extract<RebuildConfirmation, { flow: "auto-create" }>, "tableName">
      | Omit<Extract<RebuildConfirmation, { flow: "bind" }>, "tableName">,
  ) {
    const detail = (error as {
      response?: { data?: { detail?: { code?: string; table_name?: string; suggested_table_name?: string } } };
    })?.response?.data?.detail;
    if (detail?.code === "CALENDAR_REBUILD_CONFIRMATION_REQUIRED" && detail.table_name) {
      setRebuildConfirmation({ ...operation, tableName: detail.table_name });
    }
    if (
      detail?.code === "CALENDAR_DROP_NOT_PERMITTED"
      && operation.flow === "auto-create"
      && detail.suggested_table_name
    ) {
      setRenamePrompt({
        body: operation.body,
        tableName: detail.table_name ?? operation.body.table_name,
        name: detail.suggested_table_name,
      });
    }
  }

  const list = useQuery({
    queryKey: ["calendars", projectId, modelId, sourceId],
    queryFn: () => calendarApi.list(projectId, modelId, sourceId),
    enabled: open,
  });

  const typesQuery = useQuery({ ...calendarTypesQuery(projectId, modelId, sourceId), enabled: open });
  const typeOptions = typesQuery.data ?? [];
  const selectedType = typeOptions.find((type) => type.calendar_type === pickedType)
    ?? typeOptions.find((type) => type.available);
  const calendarType = selectedType?.calendar_type ?? "";
  const columnDefaults = selectedType?.columns;
  const startDate = editedStartDate ?? selectedType?.default_start_date ?? "";
  const endDate = editedEndDate ?? selectedType?.default_end_date ?? "";
  const canUseType = selectedType?.available === true;
  const hasDateRange = Boolean(startDate && endDate && startDate < endDate);

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["calendars", projectId, modelId, sourceId] });
    qc.invalidateQueries({ queryKey: ["sources", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["modelTables", projectId, modelId, sourceId] });
    qc.invalidateQueries({ queryKey: ["allModelTables", projectId, modelId] });
    // Calendar provisioning also creates a join (alias -> fact). The ERD canvas
    // reads edges from this query, so refresh it or the new link stays hidden
    // until the model is closed and reopened.
    qc.invalidateQueries({ queryKey: ["joins", projectId, modelId] });
  };

  const retailPatterns = typesQuery.data?.find((item) => item.calendar_type === "retail_445")
    ?.retail_week_patterns ?? [];
  const selectedRetailPattern = retailPattern || retailPatterns[0];
  const aliasField = aliasName.trim() || undefined;
  const effectiveFys = calendarType === "fiscal" ? fiscalStartMonth : 1;

  const scriptMut = useMutation({
    mutationFn: () =>
      calendarApi.script(projectId, modelId, sourceId, {
        dialect,
        table_name: tableName,
        start_date: startDate,
        end_date: endDate,
        calendar_type: calendarType,
        retail_week_pattern: calendarType === "retail_445" ? selectedRetailPattern : undefined,
        fiscal_year_start_month: effectiveFys,
      }),
    onSuccess: (r) => setScriptOutput(r.ddl),
  });

  function showScript() {
    if (calendarType === "retail_445" && selectedRetailPattern) {
      setRetailPattern(selectedRetailPattern);
    }
    scriptMut.mutate();
  }

  const autoMut = useMutation({
    mutationFn: (body: CalendarAutoCreateRequest) => {
      availability.assertAvailable("table", undefined);
      return calendarApi.autoCreate(projectId, modelId, sourceId, { ...body });
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (data, body, visit) => {
      if (!body.extend_existing) recordCreate(visit, "calendar", data.id, {
        ...calendarToBindPayload(data, sourceId),
        __calendar_flow: "auto-create",
        __history_provenance: data.history_provenance?.token,
        alias: body.alias,
        display_name: body.display_name,
      });
      invalidate();
      setAutoCreatedAliases(data.auto_created_aliases ?? []);
      setCalendarWarnings(data.warnings ?? []);
      setExtensionCalendar(null);
      setFlow("view");
    },
    onError: (error, body) => {
      requestRebuildConfirmation(error, { flow: "auto-create", body });
      const extracted = extractError(error, t);
      if (extracted.ddl) {
        if (body.retail_week_pattern) setRetailPattern(body.retail_week_pattern);
        setScriptOutput(extracted.ddl);
        setFlow("script");
      }
    },
  });

  const hasRequiredBindColumn =
    Boolean(bindColumns.date_column?.trim()) || Boolean(bindColumns.year_column?.trim());

  const bindMut = useMutation({
    mutationFn: (body: CalendarBindRequest) => {
      availability.assertAvailable("table", undefined);
      return calendarApi.bind(projectId, modelId, sourceId, { ...body });
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (data, variables, visit) => {
      recordCreate(visit, "calendar", data.id, {
        ...calendarToBindPayload(data, sourceId),
        alias: variables.alias,
        display_name: variables.display_name,
      });
      invalidate();
      setAutoCreatedAliases(data.auto_created_aliases ?? []);
      setCalendarWarnings(data.warnings ?? []);
      setFlow("view");
    },
    onError: (error, body) => requestRebuildConfirmation(error, { flow: "bind", body }),
  });

  const deleteMut = useMutation({
    mutationFn: (calendarId: string) => {
      // Calendar entry IDs are not declared ModelTable/column target identities.
      availability.assertAvailable("table", undefined);
      return calendarApi.deleteForUndo(projectId, modelId, sourceId, calendarId);
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (deleted, calendarId, visit) => {
      recordDelete(visit, "calendar", calendarId, { __source_id: sourceId, __recovery_token: deleted.recovery_token });
      setPendingDelete(null);
      invalidate();
    },
  });

  function switchTab(next: Flow) {
    setExtensionCalendar(null);
    setFlow(next);
    autoMut.reset();
    scriptMut.reset();
    bindMut.reset();
    setScriptOutput(null);
    setAutoCreatedAliases([]);
    setCalendarWarnings([]);
    setBindColumns({});
    setYearCaptionColumn("");
  }

  const autoCreateError = autoMut.isError ? extractError(autoMut.error, t) : null;

  const FISCAL_MONTHS: Array<[number, string]> = [
    [2, t("calendar.months.february")],
    [3, t("calendar.months.march")],
    [4, t("calendar.months.april")],
    [5, t("calendar.months.may")],
    [6, t("calendar.months.june")],
    [7, t("calendar.months.july")],
    [8, t("calendar.months.august")],
    [9, t("calendar.months.september")],
    [10, t("calendar.months.october")],
    [11, t("calendar.months.november")],
    [12, t("calendar.months.december")],
  ];

  return (
    <>
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{t("calendar.dialogTitle")}</DialogTitle>
      <DialogContent>
        <Alert severity="info" sx={{ mb: 2 }}>{t("calendar.explicitSetupHelp")}</Alert>
        {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
        <Tabs
          value={flow}
          onChange={(_, v) => switchTab(v as Flow)}
          variant="fullWidth"
          sx={{ mb: 2 }}
        >
          <Tab label={t("calendar.tabCurrent")} value="view" />
          <Tab label={t("calendar.tabAutoCreate")} value="auto-create" />
          <Tab label={t("calendar.tabGetScript")} value="script" />
          <Tab label={t("calendar.tabBindExisting")} value="bind" />
        </Tabs>

        {/* -------- Current -------- */}
        {flow === "view" && (
          <Box>
            {calendarWarnings.map((warning) => (
              <Alert key={warning} severity="warning" sx={{ mb: 2 }}
                onClose={() => setCalendarWarnings((all) => all.filter((w) => w !== warning))}>
                {warning}
              </Alert>
            ))}
            {autoCreatedAliases.length > 0 && (
              <Alert severity="info" sx={{ mb: 2 }} onClose={() => setAutoCreatedAliases([])}>
                {t("calendar.autoCreated", {
                  count: autoCreatedAliases.length,
                  aliases: autoCreatedAliases.join(", "),
                })}
                {" "}{t("calendar.autoCreatedSuffix")}
              </Alert>
            )}
            {list.isLoading && <CircularProgress size={20} />}
            {list.data && list.data.length > 0 ? (
              <List dense disablePadding>
                {list.data.map((c) => (
                  <ListItem
                    key={c.id}
                    disableGutters
                    secondaryAction={
                      <Tooltip title={t("calendar.unregisterTooltip")}>
                        <span>
                          <IconButton
                            size="small"
                            aria-label={t("calendar.deleteAction", { table: c.table_name })}
                            onClick={() => {
                              deleteMut.reset();
                              setPendingDelete(c);
                            }}
                            disabled={availability.scoped || deleteMut.isPending}
                          >
                            <DeleteOutlineIcon fontSize="small" />
                          </IconButton>
                        </span>
                      </Tooltip>
                    }
                  >
                    <ListItemText
                      primary={
                        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                          <Typography variant="body2" component="span">
                            <strong>{c.table_name}</strong>
                          </Typography>
                          <Chip size="small" label={c.dialect} />
                          {c.calendar_type && c.calendar_type !== "standard" && (
                            <Chip size="small" label={calendarTypeLabel(t, c.calendar_type, c.retail_week_pattern)} color="primary" variant="outlined" />
                          )}
                          {c.autocreated && (
                            <Button size="small" disabled={availability.scoped} onClick={() => {
                              switchTab("auto-create");
                              setExtensionCalendar(c);
                            }}>
                              {t("calendar.extendDates")}
                            </Button>
                          )}
                        </Box>
                      }
                      secondary={
                        <Typography variant="caption" color="text.secondary">
                          date={c.date_column ?? t("common.na")}, year={c.year_column ?? t("common.na")}, quarter=
                          {c.quarter_column ?? t("common.na")}, month={c.month_column ?? t("common.na")}
                        </Typography>
                      }
                    />
                  </ListItem>
                ))}
              </List>
            ) : (
              <Typography variant="body2" color="text.secondary">
                {t("calendar.noCalendarsDetail")}
              </Typography>
            )}
          </Box>
        )}

        {/* -------- Shared form fields -------- */}
        {(flow === "auto-create" || flow === "script" || flow === "bind") && (
          <Stack spacing={1.5}>
            {extensionCalendar && (
              <Typography>{t("calendar.extendHelp", { table: extensionCalendar.table_name })}</Typography>
            )}
            {!extensionCalendar && <TextField
              label={t("calendar.physicalTableName")}
              size="small"
              fullWidth
              value={tableName}
              onChange={(e) => setTableName(e.target.value)}
              helperText={t("calendar.physicalTableHelp")}
            />}
            {flow !== "script" && !extensionCalendar && (
              <TextField
                label={t("calendar.modelName")}
                size="small"
                fullWidth
                value={aliasName}
                onChange={(e) => setAliasName(e.target.value)}
                helperText={t("calendar.modelNameHelp")}
                required
              />
            )}
            {flow !== "script" && !extensionCalendar && (
              <TextField
                label={t("calendar.displayName")}
                size="small"
                fullWidth
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
              />
            )}
            {flow !== "bind" && (
              <Box sx={{ display: "flex", gap: 1 }}>
                <TextField
                  label={t("calendar.startDate")}
                  type="date"
                  size="small"
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                  sx={{ flex: 1 }}
                  InputLabelProps={{ shrink: true }}
                />
                <TextField
                  label={t("calendar.endDate")}
                  type="date"
                  size="small"
                  value={endDate}
                  onChange={(e) => setEndDate(e.target.value)}
                  sx={{ flex: 1 }}
                  InputLabelProps={{ shrink: true }}
                />
              </Box>
            )}
            {flow === "bind" && (
              <Typography variant="caption" color="text.secondary">
                {t("calendar.bindColumnHint")}
              </Typography>
            )}
            {typesQuery.isError && <Alert severity="error">{t("calendar.typesLoadFailed")}</Alert>}
            {!extensionCalendar && (
              <FormControl size="small" fullWidth disabled={!typeOptions.length}>
                <InputLabel id="calendar-type-label">{t("calendar.calendarType")}</InputLabel>
                <Select
                  labelId="calendar-type-label"
                  id="calendar-type-select"
                  value={calendarType}
                  label={t("calendar.calendarType")}
                  onChange={(e) => setCalendarType(e.target.value)}
                >
                  {calendarType === "" && <MenuItem value="">{t("common.unspecified")}</MenuItem>}
                  {typeOptions.map((option) => (
                    <MenuItem key={option.calendar_type} value={option.calendar_type} disabled={!option.available}>
                      {calendarTypeLabel(t, option.calendar_type)}
                      {option.unavailable_reason ? ` — ${option.unavailable_reason}` : ""}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            )}
            {!extensionCalendar && calendarType === "retail_445" && retailPatterns.length > 0 && (
              <FormControl size="small">
                <InputLabel id="calendar-retail-pattern-label" shrink={flow === "bind" || undefined}>
                  {t("calendar.retailPattern")}
                </InputLabel>
                <Select
                  labelId="calendar-retail-pattern-label"
                  label={t("calendar.retailPattern")}
                  value={flow === "bind" ? retailPattern : selectedRetailPattern}
                  displayEmpty={flow === "bind"}
                  notched={flow === "bind" || undefined}
                  onChange={(e) => setRetailPattern(e.target.value)}
                >
                  {flow === "bind" && (
                    <MenuItem value="">{t("calendar.keepRetailPattern", { pattern: retailPatterns[0] })}</MenuItem>
                  )}
                  {retailPatterns.map((item) => <MenuItem key={item} value={item}>{item}</MenuItem>)}
                </Select>
              </FormControl>
            )}
            {!extensionCalendar && calendarType === "fiscal" && (
              <FormControl size="small" sx={{ minWidth: 180 }}>
                <InputLabel id="calendar-fiscal-month-label">{t("calendar.fiscalStartMonth")}</InputLabel>
                <Select
                  labelId="calendar-fiscal-month-label"
                  id="calendar-fiscal-month-select"
                  value={fiscalStartMonth}
                  label={t("calendar.fiscalStartMonth")}
                  onChange={(e) => setFiscalStartMonth(Number(e.target.value))}
                >
                  {FISCAL_MONTHS.map(([num, label]) => (
                    <MenuItem key={num} value={num}>{label}</MenuItem>
                  ))}
                </Select>
              </FormControl>
            )}
            {flow === "bind" && (
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
                  gap: 1,
                }}
              >
                {BIND_COLUMN_LABELS.map((field) => {
                  const fiscalPeriod = calendarType === "fiscal" && field.key === "month_column";
                  return (
                    <TextField
                      key={field.key}
                      label={t(fiscalPeriod ? "calendar.fiscalPeriodColumn" : field.labelKey)}
                      size="small"
                      value={bindColumns[field.key] ?? ""}
                      placeholder={columnDefaults?.[field.key] ?? ""}
                      helperText={fiscalPeriod ? t("calendar.fiscalPeriodColumnHelp") :
                        field.key === "date_column" ? t("calendar.dateOrYearRequired") : " "}
                      onChange={(e) =>
                        setBindColumns((current) => ({
                          ...current,
                          [field.key]: e.target.value,
                        }))
                      }
                    />
                  );
                })}
                {columnDefaults?.year_caption_column && (
                  <TextField
                    label={t("calendar.yearCaptionColumn")}
                    size="small"
                    value={yearCaptionColumn}
                    placeholder={columnDefaults.year_caption_column}
                    helperText={t("calendar.yearCaptionColumnHelp")}
                    inputProps={{ "data-testid": "calendar-year-caption-column" }}
                    onChange={(e) => setYearCaptionColumn(e.target.value)}
                  />
                )}
              </Box>
            )}
          </Stack>
        )}

        {/* -------- Auto-create: non-DDL errors (DDL errors redirect to Script tab) -------- */}
        {flow === "auto-create" && autoCreateError && !autoCreateError.ddl && (
          <Box sx={{ mt: 1.5 }}>
            <Alert severity="warning">
              {autoCreateError.message}
            </Alert>
          </Box>
        )}

        {/* -------- Script output -------- */}
        {flow === "script" && (
          <Box sx={{ mt: 2 }}>
            {scriptMut.isPending && (
              <Box sx={{ display: "flex", justifyContent: "center", py: 2 }}>
                <CircularProgress size={20} />
              </Box>
            )}
            {scriptMut.isError && (
              <Alert severity="error" sx={{ mb: 1 }}>
                {extractError(scriptMut.error, t).message}
              </Alert>
            )}
            {scriptOutput ? (
              <>
                <Typography variant="caption" color="text.secondary">
                  {t("calendar.scriptHint")}
                </Typography>
                <Box
                  component="pre"
                  sx={{
                    p: 1,
                    mt: 0.5,
                    bgcolor: "action.hover",
                    fontSize: "0.75rem",
                    fontFamily: "monospace",
                    whiteSpace: "pre-wrap",
                    maxHeight: 240,
                    overflow: "auto",
                  }}
                >
                  {scriptOutput}
                </Box>
              </>
            ) : !scriptMut.isPending && !scriptMut.isError && (
              <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                {t("calendar.showDdlHint")}
              </Typography>
            )}
          </Box>
        )}

        {/* -------- Bind error -------- */}
        {flow === "bind" && bindMut.isError && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {extractError(bindMut.error, t).message}
          </Alert>
        )}
      </DialogContent>

      {/* -------- Action buttons -------- */}
      <DialogActions>
        <Button onClick={onClose}>{t("calendar.close")}</Button>
        {flow === "auto-create" && (
          <Button
            variant="contained"
            onClick={() => autoMut.mutate(extensionCalendar ? {
              table_name: extensionCalendar.table_name,
              start_date: startDate,
              end_date: endDate,
              fiscal_year_start_month: extensionCalendar.fiscal_year_start_month,
              calendar_type: extensionCalendar.calendar_type,
              extend_existing: true,
            } : {
              table_name: tableName,
              start_date: startDate,
              end_date: endDate,
              alias: aliasField,
              display_name: displayName.trim() || undefined,
              fiscal_year_start_month: effectiveFys,
              calendar_type: calendarType,
              retail_week_pattern: calendarType === "retail_445" ? selectedRetailPattern : undefined,
            })}
            disabled={availability.scoped || autoMut.isPending || (!extensionCalendar && (!canUseType || !hasDateRange || !tableName.trim() || !aliasField))}
          >
            {autoMut.isPending ? <CircularProgress size={16} /> : t(extensionCalendar ? "calendar.extendDates" : "calendar.generate")}
          </Button>
        )}
        {flow === "script" && !scriptOutput && (
          <Button
            variant="contained"
            onClick={showScript}
            disabled={scriptMut.isPending || !canUseType || !hasDateRange || !tableName.trim()}
          >
            {scriptMut.isPending ? <CircularProgress size={16} /> : t("calendar.showDdl")}
          </Button>
        )}
        {flow === "script" && scriptOutput && (
          <Button
            size="small"
            onClick={showScript}
            disabled={scriptMut.isPending || !canUseType || !hasDateRange || !tableName.trim()}
          >
            {scriptMut.isPending ? <CircularProgress size={16} /> : t("calendar.refresh")}
          </Button>
        )}
        {flow === "bind" && (
          <Button
            variant="contained"
            onClick={() => bindMut.mutate({
              table_name: tableName,
              ...bindColumnPayload(bindColumns),
              ...(columnDefaults?.year_caption_column && yearCaptionColumn.trim()
                ? { year_caption_column: yearCaptionColumn.trim() }
                : {}),
              alias: aliasField,
              display_name: displayName.trim() || undefined,
              fiscal_year_start_month: effectiveFys,
              calendar_type: calendarType,
              retail_week_pattern: calendarType === "retail_445" ? retailPattern || undefined : undefined,
            })}
            disabled={availability.scoped || bindMut.isPending || !canUseType || !tableName.trim() || !aliasField || !hasRequiredBindColumn}
          >
            {bindMut.isPending ? <CircularProgress size={16} /> : t("calendar.bind")}
          </Button>
        )}
      </DialogActions>
    </Dialog>
    <ConfirmDialog
      open={open && pendingDelete !== null}
      title={t("calendar.confirmDeleteTitle")}
      message={t("calendar.confirmDeleteMessage", { table: pendingDelete?.table_name ?? "" })}
      busy={deleteMut.isPending}
      errorMessage={deleteMut.isError ? extractError(deleteMut.error, t).message : undefined}
      onCancel={() => setPendingDelete(null)}
      onConfirm={() => {
        if (pendingDelete) {
          deleteMut.mutate(pendingDelete.id);
        }
      }}
    />
    <ConfirmDialog
      open={open && rebuildConfirmation !== null}
      title={t("calendar.confirmRebuildTitle")}
      message={t("calendar.confirmRebuildMessage", { table: rebuildConfirmation?.tableName ?? "" })}
      confirmLabel={t("calendar.confirmRebuildAction")}
      onCancel={() => setRebuildConfirmation(null)}
      onConfirm={() => {
        if (!rebuildConfirmation) return;
        const operation = rebuildConfirmation;
        setRebuildConfirmation(null);
        if (operation.flow === "auto-create") {
          autoMut.mutate({ ...operation.body, confirm_rebuild: true });
        } else {
          bindMut.mutate({ ...operation.body, confirm_rebuild: true });
        }
      }}
    />
    <ConfirmDialog
      open={open && renamePrompt !== null}
      destructive={false}
      title={t("calendar.dropNotPermittedTitle")}
      message={(
        <Stack spacing={2}>
          <Typography variant="body2">
            {t("calendar.dropNotPermittedMessage", { table: renamePrompt?.tableName ?? "" })}
          </Typography>
          <TextField
            label={t("calendar.dropNotPermittedName")}
            size="small"
            fullWidth
            value={renamePrompt?.name ?? ""}
            inputProps={{ "data-testid": "calendar-new-table-name" }}
            onChange={(e) => setRenamePrompt((prompt) => (prompt ? { ...prompt, name: e.target.value } : prompt))}
          />
        </Stack>
      )}
      confirmLabel={t("calendar.dropNotPermittedAction")}
      onCancel={() => setRenamePrompt(null)}
      onConfirm={() => {
        const name = renamePrompt?.name.trim();
        if (!renamePrompt || !name) return;
        const { body } = renamePrompt;
        setRenamePrompt(null);
        setTableName(name);
        autoMut.mutate({ ...body, table_name: name, confirm_rebuild: false });
      }}
    />
    </>
  );
}
