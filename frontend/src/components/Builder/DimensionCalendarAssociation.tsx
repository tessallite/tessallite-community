/**
 * DimensionCalendarAssociation — shown inside the Add/Edit Dimension dialog
 * when the selected attribute has a date/timestamp type. Lets the user
 * pick a calendar from the model, optionally create a dedicated alias, and
 * check calendar coverage.
 */
import { useEffect, useState } from "react";
import { useT } from "../../i18n";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { calendarTypeLabel } from "../calendarOptions";
import { calendarApi } from "../../api/client";
import { canPerform } from "../../auth/explorerPrivileges";
import type { CalendarTable } from "../../api/types";

export type CalendarSelection = {
  calendarId: string;
  createAlias: boolean;
  alias?: string;
};

interface Props {
  projectId: string;
  modelId: string;
  sourceId: string;
  visible: boolean;
  // F-016-23: the fact table + date column being associated, used for the
  // optional coverage check against the chosen calendar's date range.
  factTableId?: string;
  factDateColumnId?: string;
  joinedCalendarKeys?: { calendarId: string; columnName: string | null }[];
  onCalendarSelect: (selection: CalendarSelection | null) => void;
}

export default function DimensionCalendarAssociation({
  projectId,
  modelId,
  sourceId,
  visible,
  factTableId,
  factDateColumnId,
  joinedCalendarKeys,
  onCalendarSelect,
}: Props) {
  const t = useT();
  const [pickedCalendarId, setPickedCalendarId] = useState("");
  const [createAlias, setCreateAlias] = useState(false);
  const [aliasName, setAliasName] = useState("");
  const [coverageCheckId, setCoverageCheckId] = useState("");


  const calendars = useQuery({
    queryKey: ["calendars", projectId, modelId, sourceId],
    queryFn: () => calendarApi.list(projectId, modelId, sourceId),
    enabled: visible && !!sourceId,
  });

  const calendarList: CalendarTable[] = calendars.data ?? [];
  const existingCalendars = calendarList.filter((calendar) => joinedCalendarKeys?.some(
    (key) => key.calendarId === calendar.id && key.columnName === calendar.date_column,
  ));
  const availableCalendars = calendarList.filter((calendar) => !existingCalendars.includes(calendar));
  const selectedCalendarId = availableCalendars.some((calendar) => calendar.id === pickedCalendarId)
    ? pickedCalendarId : "";
  const coverageCalendarId = selectedCalendarId || (existingCalendars.length === 1 ? existingCalendars[0].id : "");
  const selectionAlreadyJoined = existingCalendars.some((calendar) => calendar.id === pickedCalendarId);

  useEffect(() => {
    if (selectionAlreadyJoined) {
      setPickedCalendarId("");
      onCalendarSelect(null);
    }
  }, [selectionAlreadyJoined, onCalendarSelect]);

  const showCoverage = Boolean(
    visible && coverageCalendarId && factTableId && factDateColumnId && canPerform("calendar.checkCoverage"),
  );
  const coverageQuery = useQuery({
    queryKey: ["calendarCoverage", projectId, modelId, sourceId, coverageCalendarId, factTableId, factDateColumnId],
    queryFn: () => calendarApi.coverage(
      projectId, modelId, sourceId, coverageCalendarId, factTableId!, factDateColumnId!,
    ),
    enabled: false,
    retry: false,
  });
  const showCoverageResult = coverageCheckId === coverageCalendarId;
  const coverage = showCoverageResult ? coverageQuery.data : undefined;

  if (!visible) return null;
  if (calendars.isLoading) return <CircularProgress size={18} />;
  if (calendars.isError) return <Alert severity="error">{t("dimCalendar.loadFailed")}</Alert>;

  function selectCalendar(calendarId: string, withAlias: boolean, alias: string) {
    onCalendarSelect(calendarId ? {
      calendarId, createAlias: withAlias, alias: withAlias ? alias.trim() || undefined : undefined,
    } : null);
  }

  function handleCalendarChange(calendarId: string) {
    setPickedCalendarId(calendarId);
    setCreateAlias(false);
    setAliasName("");
    setCoverageCheckId("");
    selectCalendar(calendarId, false, "");
  }

  return (
    <Box sx={{ mt: 2, p: 1.5, border: "1px solid", borderColor: "divider", borderRadius: 1 }}>
      <Typography variant="subtitle2" sx={{ mb: 1 }}>
        {t("dimCalendar.title")}
      </Typography>

      {calendarList.length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("dimCalendar.noCalendars")}
        </Typography>
      ) : (
        <>
          {existingCalendars.length > 0 && (
            <Alert severity="info" sx={{ mb: 1 }}>
              {t("dimCalendar.existingJoins", { calendars: existingCalendars.map((calendar) => calendar.table_name).join(", ") })}
            </Alert>
          )}
          {availableCalendars.length > 0 && (
            <FormControl fullWidth size="small" sx={{ mb: 1 }}>
              <InputLabel>{t("dimCalendar.addJoin")}</InputLabel>
              <Select inputProps={{ "aria-label": t("dimCalendar.addJoin") }}
                value={selectedCalendarId}
                label={t("dimCalendar.addJoin")}
                onChange={(e) => handleCalendarChange(e.target.value)}
              >
                <MenuItem value="">{t("dimCalendar.skipJoin")}</MenuItem>
                {availableCalendars.map((c) => (
                  <MenuItem key={c.id} value={c.id}>
                    {c.table_name}
                    {c.calendar_type && c.calendar_type !== "standard"
                      ? ` (${calendarTypeLabel(t, c.calendar_type, c.retail_week_pattern)})`
                      : ""}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          )}

          {selectedCalendarId && (
            <>
              <FormControlLabel
                control={
                  <Checkbox
                    checked={createAlias}
                    onChange={(e) => {
                      setCreateAlias(e.target.checked);
                      selectCalendar(selectedCalendarId, e.target.checked, aliasName);
                    }}
                    size="small"
                  />
                }
                label={t("dimCalendar.createAlias")}
              />
              {createAlias && (
                <TextField
                  label={t("dimCalendar.aliasName")}
                  size="small"
                  fullWidth
                  value={aliasName}
                  onChange={(e) => {
                    setAliasName(e.target.value);
                    selectCalendar(selectedCalendarId, true, e.target.value);
                  }}
                  placeholder={t("dimCalendar.aliasPlaceholder")}
                  helperText={t("dimCalendar.aliasHelperText")}
                  sx={{ mb: 1 }}
                />
              )}
            </>
          )}
          {showCoverage && (
            <Box sx={{ mt: 1 }}>
              <Button
                size="small"
                variant="outlined"
                onClick={() => {
                  setCoverageCheckId(coverageCalendarId);
                  void coverageQuery.refetch();
                }}
                disabled={coverageQuery.isFetching}
              >
                {coverageQuery.isFetching ? (
                  <CircularProgress size={16} />
                ) : (
                  t("dimCalendar.checkCoverage")
                )}
              </Button>
              {showCoverageResult && coverageQuery.isError && (
                <Alert severity="error" sx={{ mt: 1 }}>
                  {t("dimCalendar.coverageFailed")}
                </Alert>
              )}
              {coverage && !coverageQuery.isFetching && !coverageQuery.isError && (
                coverage.covered === null ? (
                  <Alert severity="warning" sx={{ mt: 1 }}>
                    {t("dimCalendar.coverageUnknown")} {coverage.warning}
                  </Alert>
                ) : coverage.covered ? (
                  <Alert severity="success" sx={{ mt: 1 }}>
                    {coverage.fact_min === null
                      ? t("dimCalendar.coverageNoFactDates")
                      : t("dimCalendar.coverageOk", {
                          calMin: coverage.calendar_min ?? "?",
                          calMax: coverage.calendar_max ?? "?",
                        })}
                  </Alert>
                ) : (
                  <Alert severity="warning" sx={{ mt: 1 }}>
                    {coverage.warning ??
                      t("dimCalendar.coverageGap", {
                        factMin: coverage.fact_min ?? "?",
                        factMax: coverage.fact_max ?? "?",
                        calMin: coverage.calendar_min ?? "?",
                        calMax: coverage.calendar_max ?? "?",
                      })}
                  </Alert>
                )
              )}
            </Box>
          )}
        </>
      )}
    </Box>
  );
}
