import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import AssessmentIcon from "@mui/icons-material/Assessment";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import WarningIcon from "@mui/icons-material/Warning";
import ErrorIcon from "@mui/icons-material/Error";
import HelpOutlineIcon from "@mui/icons-material/HelpOutline";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import { useKpis, useKpiBatchEvaluation, useBuilderWorkingScope } from "../../api/hooks";
import type { IndicatorType, Kpi, KpiEvaluateResponse } from "../../api/types";
import { extractApiError } from "../../utils/extractApiError";
import { INDICATOR_TYPE_OPTIONS } from "../KpiWizard/types";
import HelpIconButton from "../HelpIconButton";
import { useT } from "../../i18n";
import { palette, ui } from "../../theme/tokens";
import KpiCard from "../KpiScorecard/KpiCard";
import { resolveKpiDisplayStatus, unratedBandColor } from "../KpiScorecard/statusUtils";

interface Props {
  projectId: string;
  modelId: string;
}

export default function KpiScorecardTab({ projectId, modelId }: Props) {
  const t = useT();
  const [filter, setFilter] = useState<"all" | "certified" | "deprecated">(
    "all",
  );
  // F-017-25: folder and indicator-type filters + persona switcher.
  const [folderFilter, setFolderFilter] = useState<string>("__all__");
  const [indicatorFilter, setIndicatorFilter] = useState<"all" | IndicatorType>("all");
  const working = useBuilderWorkingScope(projectId, modelId, [], false);
  const { personaId } = working;
  const queryScope = { ...working.scope, principalKey: working.ready ? working.scope.principalKey : null };

  // F-017-05 / F-103-03 (Bug-9091): the scorecard is a serving/viewer surface,
  // so it reads the DEPLOYED KPI set (deployed_only) — the same rows JDBC $KPIs
  // and XMLA MDSCHEMA_KPIS advertise. A certified-but-undeployed edit must not
  // change the executive card before Deploy. The model builder (KpisPanel) keeps
  // its own live list for authoring drafts.
  // Bug-9585 (round-3 external review): a failed request must be shown as an
  // explicit, retryable error — not silently collapsed into the "no KPIs"
  // empty state, which would misrepresent an outage/permissions failure as a
  // legitimate "nothing deployed yet" finding. Mirrors UsageAnalyticsTab's
  // Bug-7459 pattern and NamedSetsScorecardTab's identical fix.
  const { data: kpis, isLoading: kpisLoading, isError: kpisError, refetch: refetchKpis } = useKpis(
    projectId, modelId, personaId || null, true, queryScope,
  );
  const [collapsedFolders, setCollapsedFolders] = useState<Set<string>>(
    new Set(),
  );

  const allKpiIds = useMemo(() => (kpis ?? []).map((k) => k.id), [kpis]);

  const {
    data: batchResult, isLoading: evalLoading, error: batchFailure, refetch: refetchEvaluation,
  } = useKpiBatchEvaluation(
    projectId,
    modelId,
    allKpiIds,
    working.ready,
    personaId || null,
    queryScope,
  );

  // Distinct folders for the folder filter dropdown.
  const folderOptions = useMemo(() => {
    const set = new Set<string>();
    for (const k of kpis ?? []) {
      if (k.display_folder) set.add(k.display_folder);
    }
    return [...set].sort();
  }, [kpis]);

  // A failed batch is an outage, not a set of KPIs without data.
  const evaluationError = batchFailure ? extractApiError(batchFailure, t("kpiScorecard.evaluationLoadError")) : null;

  const evalMap = useMemo(() => {
    const map: Record<string, KpiEvaluateResponse> = {};
    if (batchResult?.results) {
      for (const r of batchResult.results) {
        if (r.kpi_id) map[r.kpi_id] = r;
      }
    }
    return map;
  }, [batchResult]);

  const filteredKpis = useMemo(() => {
    if (!kpis) return [];
    let list = kpis;
    if (filter === "certified")
      list = list.filter((k) => k.certification_status === "certified");
    else if (filter === "deprecated")
      list = list.filter((k) => k.certification_status === "deprecated");
    // F-017-25: folder filter.
    if (folderFilter !== "__all__")
      list = list.filter((k) => k.display_folder === folderFilter);
    // F-017-25: indicator-type filter.
    if (indicatorFilter !== "all")
      list = list.filter(
        (k) => (k.indicator_type ?? "none") === indicatorFilter,
      );
    return list;
  }, [kpis, filter, folderFilter, indicatorFilter]);

  const grouped = useMemo(() => {
    const folders = new Map<string, Kpi[]>();
    const ungrouped: Kpi[] = [];
    for (const kpi of filteredKpis) {
      if (kpi.display_folder) {
        const list = folders.get(kpi.display_folder) || [];
        list.push(kpi);
        folders.set(kpi.display_folder, list);
      } else {
        ungrouped.push(kpi);
      }
    }
    const result: { folder: string | null; kpis: Kpi[] }[] = [];
    for (const [folder, list] of folders) {
      result.push({ folder, kpis: list });
    }
    if (ungrouped.length > 0) {
      result.push({ folder: null, kpis: ungrouped });
    }
    return result;
  }, [filteredKpis]);

  const statusCounts = useMemo(() => {
    let good = 0,
      warning = 0,
      poor = 0,
      unrated = 0,
      unknown = 0;
    for (const kpi of filteredKpis) {
      const ev = evalMap[kpi.id];
      const status = resolveKpiDisplayStatus(ev?.status);
      if (unratedBandColor(ev)) {
        unrated++;
        continue;
      }
      if (status === null) {
        unknown++;
        continue;
      }
      if (status === 1) good++;
      else if (status === 0) warning++;
      else poor++;
    }
    return { good, warning, poor, unrated, unknown };
  }, [filteredKpis, evalMap]);

  const toggleFolder = (folder: string) => {
    setCollapsedFolders((prev) => {
      const next = new Set(prev);
      if (next.has(folder)) next.delete(folder);
      else next.add(folder);
      return next;
    });
  };

  if (!working.ready) {
    return <Box sx={{ p: 3 }}><Alert severity={working.loading ? "info" : "warning"}>
      {t(working.loading ? "persona.choicesLoading" : "persona.scopeNotReady")}
    </Alert></Box>;
  }

  if (kpisLoading) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress sx={{ color: ui.green }} />
      </Box>
    );
  }

  if (kpisError) {
    return (
      <Box sx={{ p: 3 }}>
        <Alert
          severity="error"
          data-testid="kpi-scorecard-load-error"
          sx={{ maxWidth: 600 }}
          action={
            <Button color="inherit" size="small" onClick={() => refetchKpis()}>
              {t("common.retry")}
            </Button>
          }
        >
          {t("kpiScorecard.loadError")}
        </Alert>
      </Box>
    );
  }

  if (!kpis || kpis.length === 0) {
    return (
      <Box sx={{ p: 3 }}>
        <Alert severity="info" sx={{ maxWidth: 600 }}>
          <Typography variant="subtitle2" fontWeight={600} sx={{ mb: 0.5 }}>
            {t("kpiScorecard.noKpisTitle")}
          </Typography>
          <Typography variant="body2">
            {t("kpiScorecard.noKpisDescription")}
          </Typography>
        </Alert>
      </Box>
    );
  }

  return (
    <Box sx={{ p: 2.5, maxWidth: 1400 }}>
      {/* Header */}
      <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mb: 2.5 }}>
        <AssessmentIcon sx={{ color: ui.green, fontSize: 28 }} />
        <Typography
          variant="h6"
          fontWeight={700}
          sx={{ flex: 1, color: palette.charcoal }}
        >
          {t("kpiScorecard.title")}
        </Typography>
        <HelpIconButton href="/help/concepts/kpis.html" />
      </Stack>

      {/* Summary bar */}
      <Paper
        variant="outlined"
        sx={{
          p: 2,
          mb: 3,
          borderColor: palette.slateBorder,
          borderRadius: 2,
          bgcolor: palette.mint,
        }}
      >
        <Stack direction="row" spacing={3} flexWrap="wrap" alignItems="center">
          <Box>
            <Typography
              variant="caption"
              sx={{
                color: palette.textSecondary,
                fontSize: 10,
                textTransform: "uppercase",
                letterSpacing: 0.5,
              }}
            >
              {t("kpiScorecard.totalKpis")}
            </Typography>
            <Typography
              variant="h4"
              fontWeight={700}
              sx={{
                fontVariantNumeric: "tabular-nums",
                color: palette.charcoal,
                lineHeight: 1.2,
              }}
            >
              {filteredKpis.length}
            </Typography>
          </Box>
          <Box sx={{ width: "1px", height: 36, bgcolor: palette.slateBorder }} />
          {/* Without any evaluation every count would read unknown. */}
          {(batchResult || !evaluationError) && (<>
          <Chip
            icon={<CheckCircleIcon sx={{ fontSize: 14 }} />}
            label={`${statusCounts.good} ${t("kpiScorecard.statusGood")}`}
            size="small"
            sx={{
              fontWeight: 600,
              bgcolor: ui.greenBg,
              color: ui.green,
              "& .MuiChip-icon": { color: ui.green },
            }}
          />
          <Chip
            icon={<WarningIcon sx={{ fontSize: 14 }} />}
            label={`${statusCounts.warning} ${t("kpiScorecard.statusWarning")}`}
            size="small"
            sx={{
              fontWeight: 600,
              bgcolor: ui.goldBg,
              color: ui.goldDark,
              "& .MuiChip-icon": { color: ui.goldDark },
            }}
          />
          <Chip
            icon={<ErrorIcon sx={{ fontSize: 14 }} />}
            label={`${statusCounts.poor} ${t("kpiScorecard.statusPoor")}`}
            size="small"
            sx={{
              fontWeight: 600,
              bgcolor: ui.redBg,
              color: ui.red,
              "& .MuiChip-icon": { color: ui.red },
            }}
          />
          {statusCounts.unrated > 0 && (
            <Chip
              label={`${statusCounts.unrated} ${t("kpiScorecard.statusNone")}`}
              size="small"
              sx={{ fontWeight: 600, bgcolor: ui.mutedBg, color: ui.muted }}
            />
          )}
          {statusCounts.unknown > 0 && (
            <Chip
              icon={<HelpOutlineIcon sx={{ fontSize: 14 }} />}
              label={`${statusCounts.unknown} ${t("kpiScorecard.statusUnknown")}`}
              size="small"
              sx={{
                fontWeight: 600,
                bgcolor: ui.mutedBg,
                color: ui.muted,
                "& .MuiChip-icon": { color: ui.muted },
              }}
            />
          )}
          </>)}
          <Box sx={{ flex: 1 }} />
          <FormControl size="small" sx={{ minWidth: 140 }}>
            <InputLabel>{t("kpiScorecard.filterLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpiScorecard.filterLabel") }}
              value={filter}
              label={t("kpiScorecard.filterLabel")}
              onChange={(e) => setFilter(e.target.value as typeof filter)}
              sx={{ bgcolor: palette.white, borderRadius: 1 }}
            >
              <MenuItem value="all">{t("kpiScorecard.filterAll")}</MenuItem>
              <MenuItem value="certified">
                {t("kpiScorecard.filterCertified")}
              </MenuItem>
              <MenuItem value="deprecated">
                {t("kpiScorecard.filterDeprecated")}
              </MenuItem>
            </Select>
          </FormControl>

          {/* F-017-25: folder filter */}
          {folderOptions.length > 0 && (
            <FormControl size="small" sx={{ minWidth: 150 }}>
              <InputLabel>{t("kpiScorecard.folderLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("kpiScorecard.folderLabel") }}
                value={folderFilter}
                label={t("kpiScorecard.folderLabel")}
                onChange={(e) => setFolderFilter(e.target.value)}
                sx={{ bgcolor: palette.white, borderRadius: 1 }}
              >
                <MenuItem value="__all__">
                  {t("kpiScorecard.folderAll")}
                </MenuItem>
                {folderOptions.map((f) => (
                  <MenuItem key={f} value={f}>
                    {f}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          )}

          {/* F-017-25: indicator-type filter (the values the server accepts) */}
          <FormControl size="small" sx={{ minWidth: 150 }}>
            <InputLabel>{t("kpiScorecard.indicatorLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpiScorecard.indicatorLabel") }}
              value={indicatorFilter}
              label={t("kpiScorecard.indicatorLabel")}
              onChange={(e) =>
                setIndicatorFilter(e.target.value as typeof indicatorFilter)
              }
              sx={{ bgcolor: palette.white, borderRadius: 1 }}
            >
              <MenuItem value="all">{t("kpiScorecard.indicatorAll")}</MenuItem>
              {INDICATOR_TYPE_OPTIONS.map((opt) => (
                <MenuItem key={opt.value} value={opt.value}>{t(opt.labelKey)}</MenuItem>
              ))}
            </Select>
          </FormControl>

        </Stack>
      </Paper>

      {evaluationError && (
        <Alert
          severity="error"
          data-testid="kpi-scorecard-evaluation-error"
          sx={{ mb: 3 }}
          action={
            <Button color="inherit" size="small" onClick={() => refetchEvaluation()}>
              {t("common.retry")}
            </Button>
          }
        >
          {evaluationError}
        </Alert>
      )}

      {/* KPI card grid */}
      {grouped.map((group, gi) => (
        <Box key={gi} sx={{ mb: 3 }}>
          {group.folder && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{
                mb: 1.5,
                cursor: "pointer",
                "&:hover": { opacity: 0.8 },
              }}
              onClick={() => toggleFolder(group.folder!)}
            >
              <IconButton size="small" sx={{ p: 0 }}>
                {collapsedFolders.has(group.folder) ? (
                  <ExpandMoreIcon
                    sx={{ fontSize: 18, color: palette.textSecondary }}
                  />
                ) : (
                  <ExpandLessIcon
                    sx={{ fontSize: 18, color: palette.textSecondary }}
                  />
                )}
              </IconButton>
              <Typography
                variant="subtitle2"
                fontWeight={600}
                sx={{
                  textTransform: "uppercase",
                  fontSize: 11,
                  letterSpacing: 0.5,
                  color: palette.textSecondary,
                }}
              >
                {group.folder} ({group.kpis.length})
              </Typography>
            </Stack>
          )}
          <Collapse in={!group.folder || !collapsedFolders.has(group.folder)}>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: {
                  xs: "1fr",
                  md: "repeat(auto-fit, minmax(420px, 1fr))",
                },
                gap: 2.5,
                alignItems: "stretch",
                justifyContent: "start",
              }}
            >
              {group.kpis.map((kpi) => (
                <KpiCard
                  key={kpi.id}
                  kpi={kpi}
                  evalData={evalMap[kpi.id] ?? null}
                  loading={evalLoading}
                  error={evaluationError}
                />
              ))}
            </Box>
          </Collapse>
        </Box>
      ))}
    </Box>
  );
}
