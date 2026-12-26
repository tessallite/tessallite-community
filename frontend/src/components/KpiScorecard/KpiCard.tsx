import {
  Box,
  Chip,
  CircularProgress,
  Paper,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import WarningIcon from "@mui/icons-material/Warning";
import ErrorIcon from "@mui/icons-material/Error";
import HelpOutlineIcon from "@mui/icons-material/HelpOutline";
import CircleIcon from "@mui/icons-material/Circle";
import LockIcon from "@mui/icons-material/Lock";
import TrendingUpIcon from "@mui/icons-material/TrendingUp";
import TrendingDownIcon from "@mui/icons-material/TrendingDown";
import TrendingFlatIcon from "@mui/icons-material/TrendingFlat";
import type { Kpi, KpiEvaluateResponse } from "../../api/types";
import { useT } from "../../i18n";
import { darkPalette, palette, ui } from "../../theme/tokens";
import KpiVisual from "./KpiVisual";
import Sparkline from "./Sparkline";
import { fitFontSize } from "./fitText";
import {
  resolveKpiDisplayStatus,
  unratedBandColor,
  localizeKpiLabel,
  type KpiDisplayStatus,
} from "./statusUtils";
import {
  FORMULA_FAMILIES,
  TIME_WINDOW_PRESETS,
} from "../KpiBusinessBuilder/businessDefinition";

function localizedBusinessSummary(
  tokens: Record<string, unknown> | undefined,
  t: (key: string, vars?: Record<string, string>) => string,
): string | null {
  if (!tokens) return null;
  const ft = tokens.formula_type as string | undefined;
  if (!ft) return null;
  const parts: string[] = [];
  const mName = (tokens.measure_name as string) ?? "";

  if (ft === "single_measure") {
    const agg = (tokens.aggregation as string) ?? "sum";
    const aggLabel = t(`kpiBusiness.agg${agg.charAt(0).toUpperCase()}${agg.slice(1)}`) || agg;
    parts.push(`${aggLabel} ${t("kpiBusiness.summaryOf")} ${mName}`);
  } else if (ft === "ratio") {
    const n = (tokens.numerator_name as string) ?? "";
    const d = (tokens.denominator_name as string) ?? "";
    parts.push(`${n} / ${d}`);
  } else if (ft === "count_records") {
    parts.push(t("kpiBusiness.summaryCountRecords"));
  } else if (ft === "count_distinct") {
    const dName = (tokens.dimension_name as string) ?? "";
    parts.push(`${t("kpiBusiness.summaryDistinctCount")} ${dName}`);
  } else if (ft === "share_rank") {
    const st = (tokens.share_type as string) ?? "share_of_total";
    parts.push(`${mName} (${t(`kpiBusiness.${st === "rank" ? "rank" : st === "top_n_contribution" ? "topN" : "sharePercent"}`)})`);
  } else if (ft === "exception_sla") {
    const sla = (tokens.sla_type as string) ?? "compliance_pct";
    parts.push(`${t("kpiBusiness.summarySlA")} (${t(`kpiBusiness.sla${sla === "compliance_pct" ? "CompliancePct" : sla === "exception_count" ? "BreachCount" : "Backlog"}`)})`);
  } else {
    // Bug-7222: every formula type the backend can produce is mapped to an
    // i18n key (the finite FORMULA_FAMILIES domain). The raw-token fallback
    // survives only for a genuinely unknown value.
    const fam = FORMULA_FAMILIES.find((f) => f.type === ft);
    parts.push(fam ? t(fam.labelKey) : ft.replace(/_/g, " "));
  }

  const tcType = tokens.time_calc_type as string | undefined;
  if (tcType) {
    const tcGrain = (tokens.time_calc_grain as string) ?? "month";
    const tcPeriods = tokens.time_calc_periods as number | undefined;
    const tcLabels: Record<string, string> = {
      prior_period: t("kpiBusiness.tcPriorPeriod"),
      period_to_date: ((tokens.time_calc_period as string) ?? "YTD").toUpperCase(),
      trailing_sum: `${t("kpiBusiness.tcTrailing")} ${tcPeriods ?? ""} ${tcGrain}s`,
      moving_average: `${tcPeriods ?? ""}-${tcGrain} ${t("kpiBusiness.tcMovingAvg")}`,
      lag: t("kpiBusiness.timeCalcLag"),
      lead: t("kpiBusiness.timeCalcLead"),
      cagr: t("kpiBusiness.timeCalcCagr"),
      percentage_change: t("kpiBusiness.tcPctChange"),
      yoy_value: t("kpiBusiness.summaryYoyValue"),
      yoy_growth_pct: t("kpiBusiness.summaryYoyGrowthPct"),
    };
    parts.push(tcLabels[tcType] ?? tcType.replace(/_/g, " "));
  }

  const twPreset = tokens.time_window_preset as string | undefined;
  if (twPreset) {
    const twEntry = TIME_WINDOW_PRESETS.find((tw) => tw.preset === twPreset);
    const twLabel = twEntry ? t(twEntry.labelKey) : twPreset.replace(/_/g, " ");
    parts.push(`${t("kpiBusiness.summaryFor")} ${twLabel}`);
  }

  const filterDims = tokens.filter_dimensions as string[] | undefined;
  if (filterDims && filterDims.length > 0) {
    parts.push(`${t("kpiBusiness.summaryWhere")} ${filterDims.join("; ")}`);
  }

  return parts.join(" | ");
}

interface Props {
  kpi: Kpi;
  evalData: KpiEvaluateResponse | null;
  loading: boolean;
  /** The evaluation request failed: shown instead of "No data available". */
  error?: string | null;
}

const STATUS_ICONS: Record<KpiDisplayStatus, typeof CheckCircleIcon> = {
  1: CheckCircleIcon,
  0: WarningIcon,
  [-1]: ErrorIcon,
};

const STATUS_COLORS: Record<KpiDisplayStatus, string> = {
  1: ui.green,
  0: ui.goldDark,
  [-1]: ui.red,
};

const STATUS_BG: Record<KpiDisplayStatus, string> = {
  1: ui.greenBg,
  0: ui.goldBg,
  [-1]: ui.redBg,
};

const TABULAR_NUMS = { fontVariantNumeric: "tabular-nums" } as const;
const LABEL_STYLE = {
  color: palette.textSecondary,
  fontSize: 10,
  fontWeight: 700,
  textTransform: "uppercase",
  letterSpacing: 0,
  lineHeight: 1.2,
} as const;

// Every card body is the same height so cards in a row align. The visual
// region (gauge / bullet / rag) sits in a fixed-height slot regardless of
// presentation type.
const VISUAL_REGION_HEIGHT = 150;

function TrendArrow({
  trend,
  label,
}: {
  trend: number | null;
  label: string | null;
}) {
  const t = useT();
  if (trend === null || trend === undefined) return null;
  const config =
    trend > 0
      ? {
          Icon: TrendingUpIcon,
          color: ui.green,
          text: label || t("kpiScorecard.improving"),
        }
      : trend < 0
        ? {
            Icon: TrendingDownIcon,
            color: ui.red,
            text: label || t("kpiScorecard.declining"),
          }
        : {
            Icon: TrendingFlatIcon,
            color: ui.muted,
            text: label || t("kpiScorecard.flat"),
          };
  return (
    <Tooltip title={config.text}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.25 }}>
        <config.Icon sx={{ fontSize: 16, color: config.color }} />
        {label && (
          <Typography
            variant="caption"
            sx={{ fontWeight: 600, fontSize: 11, color: config.color }}
          >
            {label}
          </Typography>
        )}
      </Box>
    </Tooltip>
  );
}

// Compact stat tile used three-up under the visual — identical dimensions so
// the indicator row is uniform across every card.
function StatTile({
  label,
  value,
  color,
  borderColor,
}: {
  label: string;
  value: string;
  color?: string;
  borderColor?: string;
}) {
  return (
    <Box
      sx={{
        p: 1.1,
        borderRadius: 1,
        bgcolor: "rgba(248,250,252,0.92)",
        border: `1px solid ${borderColor ?? `${palette.slateBorder}B3`}`,
        boxShadow: "inset 0 1px 0 rgba(255,255,255,0.8)",
        textAlign: "center",
        minHeight: 60,
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
      }}
    >
      <Typography variant="caption" sx={LABEL_STYLE}>
        {label}
      </Typography>
      <Typography
        variant="h6"
        fontWeight={700}
        sx={{
          color: color ?? palette.charcoal,
          mt: 0.4,
          // Fit long figures (e.g. a multi-million currency gap) on one line
          // rather than wrapping/overflowing the narrow tile.
          fontSize: `${fitFontSize(value, 1.05, 9, 0.72)}rem`,
          lineHeight: 1.2,
          whiteSpace: "nowrap",
          ...TABULAR_NUMS,
        }}
      >
        <bdi>{value}</bdi>
      </Typography>
    </Box>
  );
}

export default function KpiCard({ kpi, evalData, loading, error = null }: Props) {
  const t = useT();
  // The card itself stays light; its visual region follows the workspace mode
  // so the charts' mode-aware labels always sit on the surface they suit.
  const darkVisual = useTheme().palette.mode === "dark";
  const deprecated = kpi.certification_status === "deprecated";
  const certified = kpi.certification_status === "certified";
  const businessSummary = localizedBusinessSummary(
    kpi.business_definition?._compiled?.summary_tokens as Record<string, unknown> | undefined,
    t,
  ) ?? kpi.business_definition?._compiled?.summary ?? null;

  const primaryValue =
    evalData?.formatted_value ??
    (evalData?.value !== null && evalData?.value !== undefined
      ? String(evalData.value)
      : null);
  const targetValue =
    evalData?.formatted_target ??
    evalData?.formatted_goal ??
    (evalData?.target !== null && evalData?.target !== undefined
      ? String(evalData.target)
      : evalData?.goal !== null && evalData?.goal !== undefined
        ? String(evalData.goal)
        : null);

  const statusNum = resolveKpiDisplayStatus(evalData?.status);
  const unratedColor = unratedBandColor(evalData);
  const isScored = statusNum !== null || unratedColor !== null;
  // F-017-17 (Bug-853): prefer the backend-matched band colour so a custom band
  // colour flows through; fall back to the local RAG constant by status.
  const statusColor =
    evalData?.status_color ??
    (statusNum !== null ? STATUS_COLORS[statusNum] : ui.muted);

  // F-017-02 (Bug-7988): the percent shown in the trend chip is the
  // direction-normalised change so its sign agrees with the improving/declining
  // colour. Fall back to the raw percent only for legacy responses that predate
  // the normalised field (null when neither is available).
  const trendChipPct =
    evalData?.trend_pct_normalised ?? evalData?.trend_pct ?? null;

  // Bug-4255: a composite KPI is "degraded" when it scored from its working
  // inputs but at least one child KPI failed to evaluate. Surface a badge with
  // a tooltip naming the broken children so the failure is visible rather than
  // silently absorbed.
  const isDegraded =
    evalData?.composite_status === "degraded" &&
    Boolean(evalData?.errored_children?.length);
  const degradedTooltip = isDegraded
    ? t("kpiScorecard.degradedTooltip", {
        children: (evalData?.errored_children ?? [])
          .map((ec) =>
            t("kpiScorecard.erroredChild", {
              name: ec.kpi_name,
              reason: ec.error_reason,
            }),
          )
          .join("; "),
      })
    : "";

  // Bug-8449 / Bug-8427: the KPI produced no value because the model's
  // row-level security denies this caller every row. Without this badge the
  // card is indistinguishable from a genuinely empty slice, and a modeller
  // spends their time debugging a measure that is perfectly correct.
  const isRowSecurityRestricted = Boolean(evalData?.row_security_restricted);

  const presentationType = kpi.presentation_type ?? "";
  // Every presentation type now renders a visual (Bug-5343: traffic_light is a
  // real lamp, no longer a no-op that collapsed to the bare number).
  const hasVisual = Boolean(presentationType);
  // Status-driven accent (Bug-5344): the prominent left rail must reflect the
  // KPI's status, not a hardcoded green that makes every card read "on track".
  const accentColor = isScored ? statusColor : palette.primaryGreen;

  const goalDeltaLabel = evalData?.formatted_percentage_variance
    ? t("kpiScorecard.fromGoal", { pct: evalData.formatted_percentage_variance })
    : null;

  const statusDisplayLabel =
    statusNum === 1
      ? t("kpiScorecard.statusGood")
      : statusNum === -1
        ? t("kpiScorecard.statusPoor")
        : statusNum === 0
          ? t("kpiScorecard.statusWarning")
          : t("kpiScorecard.statusUnknown");
  const StatusIcon =
    statusNum !== null && statusNum !== undefined
      ? (STATUS_ICONS[statusNum] ?? WarningIcon)
      : unratedColor
        ? CircleIcon
        : HelpOutlineIcon;

  const hasSparkline =
    evalData?.trend_series && evalData.trend_series.length > 1;

  return (
    <Paper
      variant="outlined"
      sx={{
        position: "relative",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        opacity: deprecated ? 0.55 : 1,
        borderColor: isScored ? `${statusColor}55` : palette.slateBorder,
        borderRadius: 1,
        overflow: "hidden",
        bgcolor: palette.white,
        boxShadow: "0 1px 2px rgba(15,23,42,0.04)",
        transition:
          "box-shadow 0.25s ease, border-color 0.25s ease, transform 0.2s ease",
        "&:hover": {
          borderColor: accentColor,
          boxShadow:
            "0 14px 34px rgba(15,23,42,0.12), 0 2px 8px rgba(15,23,42,0.06)",
          transform: "translateY(-1px)",
        },
      }}
    >
      <Box
        sx={{
          position: "absolute",
          left: 0,
          top: 0,
          bottom: 0,
          width: 5,
          bgcolor: accentColor,
          opacity: deprecated ? 0.45 : 1,
        }}
      />

      <Box
        sx={{
          p: 2,
          pl: 2.75,
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {/* Header */}
        <Stack
          direction="row"
          alignItems="flex-start"
          justifyContent="space-between"
          spacing={1.25}
          sx={{ mb: 1.25, minHeight: 34 }}
        >
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography
              variant="subtitle2"
              fontWeight={800}
              sx={{
                overflow: "hidden",
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
                color: palette.charcoal,
                textDecoration: deprecated ? "line-through" : "none",
                fontSize: 14,
                lineHeight: 1.25,
              }}
              title={kpi.display_name || kpi.name}
            >
              <bdi>{kpi.display_name || kpi.name}</bdi>
            </Typography>
            {kpi.display_folder && (
              <Typography
                variant="caption"
                sx={{
                  display: "block",
                  color: palette.textSecondary,
                  fontSize: 10,
                  lineHeight: 1.2,
                  mt: 0.25,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                <bdi>{kpi.display_folder}</bdi>
              </Typography>
            )}
            {businessSummary && (
              <Typography
                variant="caption"
                sx={{
                  display: "block",
                  color: palette.textSecondary,
                  fontSize: 10.5,
                  lineHeight: 1.25,
                  mt: 0.5,
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
                title={businessSummary}
              >
                {businessSummary}
              </Typography>
            )}
          </Box>

          <Stack direction="row" spacing={0.5} flexShrink={0}>
            {isRowSecurityRestricted && (
              <Tooltip title={t("kpiScorecard.rowSecurityRestrictedTooltip")}>
                <Chip
                  icon={<LockIcon sx={{ fontSize: 13 }} />}
                  label={t("kpiScorecard.rowSecurityRestrictedBadge")}
                  size="small"
                  sx={{
                    fontSize: 9,
                    height: 22,
                    bgcolor: ui.goldBg,
                    color: ui.goldDark,
                    fontWeight: 700,
                    border: `1px solid ${ui.goldDark}30`,
                    borderRadius: 1,
                    "& .MuiChip-icon": { color: ui.goldDark },
                  }}
                />
              </Tooltip>
            )}
            {isDegraded && (
              <Tooltip title={degradedTooltip}>
                <Chip
                  icon={<WarningIcon sx={{ fontSize: 13 }} />}
                  label={t("kpiScorecard.degradedBadge")}
                  size="small"
                  sx={{
                    fontSize: 9,
                    height: 22,
                    bgcolor: ui.goldBg,
                    color: ui.goldDark,
                    fontWeight: 700,
                    border: `1px solid ${ui.goldDark}30`,
                    borderRadius: 1,
                    "& .MuiChip-icon": { color: ui.goldDark },
                  }}
                />
              </Tooltip>
            )}
            {certified && (
              <Chip
                label={t("kpiScorecard.certified")}
                size="small"
                sx={{
                  fontSize: 9,
                  height: 22,
                  bgcolor: ui.greenBg,
                  color: ui.green,
                  fontWeight: 700,
                  letterSpacing: 0,
                  border: `1px solid ${ui.green}30`,
                  borderRadius: 1,
                }}
              />
            )}
            {deprecated && (
              <Chip
                label={t("kpiScorecard.deprecated")}
                size="small"
                sx={{
                  fontSize: 9,
                  height: 22,
                  bgcolor: ui.goldBg,
                  color: ui.goldDark,
                  fontWeight: 700,
                  border: `1px solid ${ui.goldDark}30`,
                  borderRadius: 1,
                }}
              />
            )}
          </Stack>
        </Stack>

        {kpi.description && (
          <Typography
            variant="caption"
            sx={{
              overflow: "hidden",
              display: "-webkit-box",
              WebkitLineClamp: 2,
              WebkitBoxOrient: "vertical",
              color: palette.textSecondary,
              fontSize: 11,
              lineHeight: 1.35,
              minHeight: 30,
              mb: 1.25,
            }}
          >
            <bdi>{kpi.description}</bdi>
          </Typography>
        )}

        {loading ? (
          <Box
            sx={{
              flex: 1,
              display: "flex",
              justifyContent: "center",
              alignItems: "center",
              minHeight: 170,
            }}
          >
            <CircularProgress size={28} sx={{ color: ui.green }} />
          </Box>
        ) : evalData ? (
          <Stack spacing={1.35} sx={{ flex: 1 }}>
            {/* Visual region — fixed height for every presentation type */}
            <Box
              sx={{
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
                height: VISUAL_REGION_HEIGHT,
                overflow: "hidden",
                borderRadius: 1,
                bgcolor: darkVisual ? darkPalette.paper : "rgba(248,250,252,0.72)",
                border: `1px solid ${darkVisual ? darkPalette.divider : `${palette.slateBorder}80`}`,
              }}
            >
              {hasVisual ? (
                <KpiVisual
                  presentationType={kpi.presentation_type}
                  presentationMeta={kpi.presentation_meta}
                  evalData={evalData}
                  direction={kpi.direction}
                  size={210}
                  showDetail={false}
                />
              ) : (
                <Typography
                  variant="h3"
                  fontWeight={800}
                  sx={{
                    color: darkVisual ? darkPalette.charcoal : palette.charcoal,
                    fontSize: `${fitFontSize(primaryValue, 2.3, 7, 1.5)}rem`,
                    lineHeight: 1.1,
                    whiteSpace: "nowrap",
                    ...TABULAR_NUMS,
                  }}
                >
                  <bdi>{primaryValue ?? "—"}</bdi>
                </Typography>
              )}
            </Box>

            {/* Primary readout — the hero value appears here only when a chart
                occupies the visual region (otherwise it is the visual region). */}
            {(hasVisual || goalDeltaLabel) && (
              <Box sx={{ textAlign: "center" }}>
                {hasVisual && (
                  <>
                    <Typography variant="caption" sx={{ ...LABEL_STYLE }}>
                      {kpi.unit_label || t("kpiScorecard.currentScore")}
                    </Typography>
                    <Typography
                      variant="h4"
                      fontWeight={800}
                      sx={{
                        color: palette.charcoal,
                        // Calibrated to stay proportional to the compact visual and
                        // visually consistent across the grid: a moderate base that
                        // only eases down for long values, with a high floor so cards
                        // never jump between huge and tiny (Bug-5345).
                        fontSize: `${fitFontSize(primaryValue, 1.85, 8, 1.45)}rem`,
                        lineHeight: 1.1,
                        mt: 0.25,
                        whiteSpace: "nowrap",
                        ...TABULAR_NUMS,
                      }}
                    >
                      <bdi>{primaryValue ?? "—"}</bdi>
                    </Typography>
                  </>
                )}
                {goalDeltaLabel && (
                  <Typography
                    variant="caption"
                    sx={{
                      display: "block",
                      color: palette.textSecondary,
                      fontSize: 11.5,
                      mt: 0.25,
                      ...TABULAR_NUMS,
                    }}
                  >
                    {goalDeltaLabel}
                  </Typography>
                )}
              </Box>
            )}

            {/* Uniform indicator tiles — Goal and Gap render when available */}
            {(targetValue || evalData.formatted_variance) && (
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                  gap: 1,
                }}
              >
                <StatTile
                  label={t("kpiScorecard.goalLabel")}
                  value={targetValue ?? "—"}
                />
                <StatTile
                  label={t("kpiScorecard.gapToGoal")}
                  value={evalData.formatted_variance ?? "—"}
                  color={statusColor}
                  borderColor={`${statusColor}33`}
                />
              </Box>
            )}

            {trendChipPct !== null && (
              <Box sx={{ display: "flex", justifyContent: "center" }}>
                <Tooltip
                  // F-017-02: keep the raw movement discoverable as an explicitly
                  // labelled detail, without ever showing it as the headline sign.
                  title={
                    evalData.trend_pct !== null && evalData.trend_pct !== undefined
                      ? t("kpiScorecard.rawChangeDetail", {
                          pct: `${evalData.trend_pct > 0 ? "+" : ""}${(evalData.trend_pct * 100).toFixed(1)}%`,
                        })
                      : ""
                  }
                >
                  <Chip
                    size="small"
                    // F-017-02 (Bug-7988): render the DIRECTION-NORMALISED percent
                    // so the sign agrees with the chip colour. A lower-is-better
                    // cost falling 100 -> 80 shows "+20.0%" in green (improving),
                    // never the raw "-20.0%" beside an improving colour.
                    label={<bdi>{`${trendChipPct > 0 ? "+" : ""}${(trendChipPct * 100).toFixed(1)}%`}</bdi>}
                    sx={{
                      fontSize: 10.5,
                      fontWeight: 700,
                      height: 22,
                      borderRadius: 1,
                      // F-017-02 (Fable R1): use a NEUTRAL colour for the stable
                      // band (trend === 0) so a small-negative normalised percent
                      // inside the dead band does not show as red (wrong) or green
                      // with a negative sign (contradictory). Improving = green,
                      // declining = red, stable = gold/amber (same palette as the
                      // status-0 "Near Target" chip).
                      bgcolor:
                        evalData.trend === 1 ? ui.greenBg
                        : evalData.trend === -1 ? ui.redBg
                        : ui.goldBg,
                      color:
                        evalData.trend === 1 ? ui.green
                        : evalData.trend === -1 ? ui.red
                        : ui.goldDark,
                      ...TABULAR_NUMS,
                    }}
                  />
                </Tooltip>
              </Box>
            )}

            {/* Status footer + trend */}
            <Box sx={{ flex: 1, display: "flex", flexDirection: "column", justifyContent: "flex-end" }}>
              <Box
                sx={{
                  px: 1.5,
                  py: 0.85,
                  borderRadius: 999,
                  bgcolor: unratedColor ? `${unratedColor}14` : STATUS_BG[statusNum ?? 0] ?? ui.mutedBg,
                  border: `1px solid ${statusColor}40`,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  gap: 0.75,
                }}
              >
                <StatusIcon sx={{ fontSize: 17, color: statusColor }} />
                <Typography
                  variant="body2"
                  sx={{ color: palette.charcoal, fontSize: 12.5, overflowWrap: "anywhere" }}
                >
                  <Box component="span" sx={{ fontWeight: 700 }}>
                    {t("kpiScorecard.statusPrefix")}:
                  </Box>{" "}
                  {/* F-017-18: translate the backend's default-preset label;
                      custom band labels pass through verbatim. */}
                  {localizeKpiLabel(evalData.status_label, t) ?? statusDisplayLabel}
                </Typography>
                {evalData.trend !== null && evalData.trend !== undefined && (
                  <TrendArrow
                    trend={evalData.trend}
                    label={localizeKpiLabel(evalData.trend_label, t)}
                  />
                )}
              </Box>
              {evalData.evaluation_failed &&
                evalData.evaluation_failure_reason &&
                evalData.evaluation_failure_reason !== evalData.status_label && (
                  <Typography variant="caption" color="warning.dark" sx={{ mt: 0.5 }}>
                    {localizeKpiLabel(evalData.evaluation_failure_reason, t)}
                  </Typography>
                )}

              {hasSparkline && (
                <Box
                  sx={{
                    mt: 1,
                    height: 40,
                    display: "flex",
                    justifyContent: "flex-end",
                    alignItems: "center",
                    opacity: 0.88,
                  }}
                >
                  <Sparkline
                    data={evalData.trend_series!}
                    trend={evalData.trend ?? null}
                    width={140}
                    height={40}
                  />
                </Box>
              )}
            </Box>
          </Stack>
        ) : (
          <Box
            sx={{
              flex: 1,
              minHeight: 170,
              textAlign: "center",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              borderRadius: 1,
              bgcolor: palette.mint,
              border: `1px dashed ${palette.slateBorder}`,
            }}
          >
            <Typography
              variant="caption"
              role={error ? "alert" : undefined}
              sx={{ color: error ? ui.red : palette.textSecondary, fontSize: 11 }}
            >
              {error ?? t("kpiScorecard.noDataAvailable")}
            </Typography>
          </Box>
        )}
      </Box>
    </Paper>
  );
}
