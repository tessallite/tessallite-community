import { useEffect, useId, useState } from "react";
import { addKpiDecimal, displayKpiBandBoundary, kpiTargetScale, multiplyKpiDecimal } from "../../utils/kpiDecimal";
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControl,
  FormControlLabel,
  IconButton,
  InputLabel,
  MenuItem,
  Popover,
  Select,
  Switch,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import ArrowUpwardIcon from "@mui/icons-material/ArrowUpward";
import ArrowDownwardIcon from "@mui/icons-material/ArrowDownward";
import { useT } from "../../i18n";
import { kpisApi } from "../../api/client";
import type {
  KpiPresentationMeta,
  KpiThresholdBand,
} from "../../api/types_domains/kpis";

// Percentage-of-target bands are stored in ratio scale (0-1) to match backend.
// The UI displays them multiplied by 100 (so users see "80" meaning 80%).
const BANDS_HIGHER: KpiThresholdBand[] = [
  { label: "Off Target", status: -1, color: "#D32F2F", min: null, max: 0.80 },
  { label: "Near Target", status: 0, color: "#F57C00", min: 0.80, max: 1.00 },
  { label: "On Track", status: 1, color: "#388E3C", min: 1.00, max: null },
];

const LEGACY_WIZARD_BOUNDARIES = [0, 50, 80, 100];

const BANDS_CLOSER: KpiThresholdBand[] = [
  { label: "Off Target", status: -1, color: "#D32F2F", min: null, max: 0.80 },
  { label: "Near Target", status: 0, color: "#F57C00", min: 0.80, max: 0.90 },
  { label: "On Track", status: 1, color: "#388E3C", min: 0.90, max: null },
];

// closer_is_better variance evaluation matches against RAW DEVIATION (0 =
// perfect), so bands are deviation-ordered — green at the low end, badness
// increasing upward. Mirrors the backend "variance" preset (kpi_threshold.py).
const BANDS_VARIANCE: KpiThresholdBand[] = [
  { label: "On Track", status: 1, color: "#388E3C", min: null, max: 0.10 },
  { label: "Near Target", status: 0, color: "#F57C00", min: 0.10, max: 0.20 },
  { label: "Off Target", status: -1, color: "#D32F2F", min: 0.20, max: null },
];

// F-017-01 / F-103-06: directional (higher/lower) variance is SIGNED favourable
// — positive = beating the goal. Bands are favourable-ordered around zero, so a
// cost KPI beating budget is green and one missing it is red. Mirrors the
// backend "variance_directional" preset. For percentage_variance the boundaries
// read as -20% / 0% variance; for absolute_variance they are scaled by |target|.
const BANDS_VARIANCE_DIRECTIONAL: KpiThresholdBand[] = [
  { label: "Off Target", status: -1, color: "#D32F2F", min: null, max: -0.20 },
  { label: "Near Target", status: 0, color: "#F57C00", min: -0.20, max: 0.0 },
  { label: "On Track", status: 1, color: "#388E3C", min: 0.0, max: null },
];

// z_score: bands match against the z-score (direction-normalised so higher =
// better). percentile_rank: bands match against the 0-100 percentile (higher =
// better, inverted for lower_is_better by the backend).
const BANDS_ZSCORE: KpiThresholdBand[] = [
  { label: "Off Target", status: -1, color: "#D32F2F", min: null, max: -1.0 },
  { label: "Near Target", status: 0, color: "#F57C00", min: -1.0, max: 1.0 },
  { label: "On Track", status: 1, color: "#388E3C", min: 1.0, max: null },
];

const BANDS_ZSCORE_CLOSER: KpiThresholdBand[] = [
  BANDS_ZSCORE[0],
  { ...BANDS_ZSCORE[1], max: -0.5 },
  { ...BANDS_ZSCORE[2], min: -0.5 },
];

// F-017-10: percentile_rank default bands must match the backend
// "percentile_rank" preset (25 / 50), not the old 33 / 67, so a wizard-authored
// KPI classifies identically to an API evaluate that falls through to backend
// defaults. Pinned by a contract test against get_preset_bands("percentile_rank").
const BANDS_PERCENTILE: KpiThresholdBand[] = [
  { label: "Off Target", status: -1, color: "#D32F2F", min: null, max: 25 },
  { label: "Near Target", status: 0, color: "#F57C00", min: 25, max: 50 },
  { label: "On Track", status: 1, color: "#388E3C", min: 50, max: null },
];

function defaultBandsForDirection(direction?: string, evaluationType?: string): KpiThresholdBand[] {
  if (evaluationType === "absolute_value") return [];
  if (evaluationType === "absolute_variance" || evaluationType === "percentage_variance") {
    // Directional (higher/lower) variance is signed favourable; closer keeps the
    // deviation-ordered preset. Mirrors backend _get_default_bands.
    if (direction === "higher_is_better" || direction === "lower_is_better") {
      return BANDS_VARIANCE_DIRECTIONAL;
    }
    return BANDS_VARIANCE;
  }
  if (evaluationType === "z_score") {
    return direction === "closer_is_better" ? BANDS_ZSCORE_CLOSER : BANDS_ZSCORE;
  }
  if (evaluationType === "percentile_rank") return BANDS_PERCENTILE;
  if (direction === "closer_is_better") return BANDS_CLOSER;
  return BANDS_HIGHER;
}

export function createDefaultPresentationMeta(
  target?: number | string | null,
  direction?: string,
  forceEvaluationType?: string,
): KpiPresentationMeta & { bands: KpiThresholdBand<number | string>[] } {
  // F-017-20: the spec default evaluation type is percentage_of_target ("most
  // common"), and the engine defaults a null presentation_meta to it — so seed
  // KPIs (null meta) and wizard-authored KPIs must default to the same basis, or
  // two visually identical KPIs classify on different scales.
  const effectiveType = forceEvaluationType ?? "percentage_of_target";
  const baseBands = defaultBandsForDirection(direction, effectiveType);

  if (effectiveType !== "absolute_variance") {
    return { evaluation_type: effectiveType, bands: baseBands };
  }
  // Absolute variance bands are in the measure's own units.
  const scale = kpiTargetScale(target);
  return {
    evaluation_type: effectiveType,
    bands: baseBands.map((band) => ({
      ...band,
      min: band.min === null ? null : multiplyKpiDecimal(band.min, scale),
      max: band.max === null ? null : multiplyKpiDecimal(band.max, scale),
    })),
  };
}

export function presentationMetaForDirection(
  meta: KpiPresentationMeta | null,
  direction: string,
): KpiPresentationMeta | null {
  if (direction === "closer_is_better" && meta?.evaluation_type === "absolute_value") {
    return { ...meta, evaluation_type: "percentage_of_target", bands: [] };
  }
  return meta;
}

const COLOUR_SWATCHES = [
  "#D32F2F",
  "#F57C00",
  "#FBC02D",
  "#388E3C",
  "#1565C0",
  "#0D47A1",
  "#7B1FA2",
  "#00838F",
  "#E65100",
  "#757575",
  "#4E342E",
  "#9E9E9E",
];

function ColourPickerPopover({
  currentColor,
  onSelect,
  anchorEl,
  onClose,
}: {
  currentColor: string;
  onSelect: (color: string) => void;
  anchorEl: HTMLElement | null;
  onClose: () => void;
}) {
  const t = useT();
  const [customHex, setCustomHex] = useState(currentColor);

  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
    >
      <Box sx={{ p: 1.5, width: 200 }}>
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mb: 1.5 }}>
          {COLOUR_SWATCHES.map((c) => (
            <Box
              key={c}
              onClick={() => { onSelect(c); onClose(); }}
              sx={{
                width: 28,
                height: 28,
                borderRadius: "4px",
                backgroundColor: c,
                border: c === currentColor ? "2px solid #000" : "1px solid rgba(0,0,0,0.15)",
                cursor: "pointer",
                "&:hover": { transform: "scale(1.15)", transition: "transform 0.1s" },
              }}
            />
          ))}
        </Box>
        <Box sx={{ display: "flex", gap: 0.5, alignItems: "center" }}>
          <TextField
            size="small"
            label={t("kpis.wizard.v2.customHex")}
            value={customHex}
            onChange={(e) => setCustomHex(e.target.value)}
            inputProps={{ maxLength: 7 }}
            sx={{ flex: 1, "& input": { fontFamily: "monospace", fontSize: 13 } }}
          />
          <Button
            size="small"
            variant="outlined"
            disabled={!/^#[0-9A-Fa-f]{6}$/.test(customHex)}
            onClick={() => { onSelect(customHex); onClose(); }}
          >
            OK
          </Button>
        </Box>
      </Box>
    </Popover>
  );
}

interface Props {
  meta: KpiPresentationMeta | null;
  savedBands?: KpiPresentationMeta["bands"];
  direction: string;
  target?: number | string | null;
  dynamicTarget?: boolean;
  projectId?: string;
  modelId?: string;
  onChange: (meta: KpiPresentationMeta) => void;
  onBandsCustomized?: (customized: boolean) => void;
  showHeading?: boolean;
}

function BoundaryInput({ label, value, percentage, onChange }: {
  label: string;
  value: number | string | null;
  percentage: boolean;
  onChange: (value: number | string | null) => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const displayed = value == null ? "" : displayKpiBandBoundary(value, percentage);
  return (
    <TextField
      size="small"
      label={label}
      type="text"
      inputProps={{ inputMode: "decimal" }}
      value={draft ?? displayed}
      onChange={(e) => {
        const text = e.target.value;
        // Keep intermediate input such as "80." while the parent receives
        // exact ratio values. Render normalized values only after editing.
        setDraft(text);
        onChange(text === "" ? null : percentage ? multiplyKpiDecimal(text, "0.01") : text);
      }}
      onBlur={() => setDraft(null)}
      sx={{ flex: 1 }}
    />
  );
}

const COLORBLIND_COLORS: Record<string, string> = {
  "#D32F2F": "#757575",
  "#F57C00": "#E65100",
  "#388E3C": "#1565C0",
};

export function KpiThresholdEditor({
  meta, savedBands, direction, target, dynamicTarget, projectId, modelId,
  onChange, onBandsCustomized, showHeading = true,
}: Props) {
  const t = useT();

  const m = meta ?? {};
  const evaluationType = m.evaluation_type ?? "percentage_of_target";
  const colorblind = m.colorblind ?? false;
  const needsAbsoluteDefaults = evaluationType === "absolute_value" && !m.bands?.length;
  const staticTarget = target === "" ? undefined : target ?? undefined;
  const defaultsKey = JSON.stringify([projectId, modelId, direction, staticTarget, colorblind]);
  const [absoluteDefaults, setAbsoluteDefaults] = useState<{
    key: string;
    bands: KpiThresholdBand<number | string>[] | null;
  } | null>(null);
  useEffect(() => {
    if (!needsAbsoluteDefaults || !projectId || !modelId) return;
    const request = new AbortController();
    kpisApi.absoluteValueDefaultBands(projectId, modelId, { direction, target: staticTarget, colorblind }, request.signal)
      .then((bands) => {
        if (!request.signal.aborted) setAbsoluteDefaults({ key: defaultsKey, bands });
      })
      .catch(() => {
        if (!request.signal.aborted) setAbsoluteDefaults({ key: defaultsKey, bands: null });
      });
    return () => request.abort();
  }, [needsAbsoluteDefaults, projectId, modelId, direction, staticTarget, colorblind, defaultsKey]);
  const currentAbsoluteDefaults = absoluteDefaults?.key === defaultsKey ? absoluteDefaults : null;
  function defaultBands(type: string) {
    if (type === "absolute_value") return currentAbsoluteDefaults?.bands ?? [];
    const { bands } = createDefaultPresentationMeta(target, direction, type);
    return colorblind
      ? bands.map((band) => ({ ...band, color: COLORBLIND_COLORS[band.color] ?? band.color }))
      : bands;
  }
  const bands = m.bands?.length ? m.bands : defaultBands(evaluationType);
  const percentOfTarget = evaluationType === "percentage_of_target";
  // Saved bands have no authoring provenance. Even the old default values
  // can be intentional ratios, so conversion always requires confirmation.
  const canConvertSavedBands = percentOfTarget && savedBands === bands &&
    bands.some(({ min, max }) => Math.abs(Number(min)) > 1 || Math.abs(Number(max)) > 1);
  const canRepairLegacyPreset = canConvertSavedBands &&
    bands.length === LEGACY_WIZARD_BOUNDARIES.length - 1 &&
    bands.every(({ min, max }, index) =>
      min != null && multiplyKpiDecimal(min, 1) === LEGACY_WIZARD_BOUNDARIES[index] &&
      max != null && multiplyKpiDecimal(max, 1) === LEGACY_WIZARD_BOUNDARIES[index + 1],
    );

  const [pickerAnchor, setPickerAnchor] = useState<HTMLElement | null>(null);
  const [pickerBandIdx, setPickerBandIdx] = useState<number>(0);
  const [confirmConversion, setConfirmConversion] = useState(false);
  const conversionTitleId = useId();
  const conversionDescriptionId = useId();

  function updateMeta(patch: Record<string, unknown>) {
    onChange({ ...m, evaluation_type: evaluationType, ...patch });
  }

  function updateBand(index: number, patch: Partial<KpiThresholdBand<number | string>>) {
    const updated = bands.map((b, i) => (i === index ? { ...b, ...patch } : b));
    updateMeta({ bands: updated });
    onBandsCustomized?.(true);
  }

  function setBandStatus(index: number, status: string) {
    if (status !== "") {
      updateBand(index, { status: Number(status) as -1 | 0 | 1 });
      return;
    }
    updateMeta({ bands: bands.map((band, i) => {
      if (i !== index) return band;
      const { status: _removed, ...unrated } = band;
      return unrated;
    }) });
    onBandsCustomized?.(true);
  }

  function convertSavedBands(openOuterBounds: boolean) {
    setConfirmConversion(false);
    if (!canConvertSavedBands || (openOuterBounds && !canRepairLegacyPreset)) return;
    updateMeta({ bands: bands.map((band, index) => ({
      ...band,
      min: band.min == null || (openOuterBounds && index === 0)
        ? null : multiplyKpiDecimal(band.min, "0.01"),
      max: band.max == null || (openOuterBounds && index === bands.length - 1)
        ? null : multiplyKpiDecimal(band.max, "0.01"),
    })) });
    onBandsCustomized?.(true);
  }

  function addBand() {
    if (!bands.length || bands.length >= 5) return;
    const last = bands[bands.length - 1];
    let increment = 20;
    if (evaluationType === "percentage_of_target" || evaluationType === "percentage_variance") {
      increment = 0.2;
    } else if (evaluationType === "z_score") {
      increment = 1;
    }
    const boundary = last.max ?? addKpiDecimal(last.min ?? 0, increment);
    const newBand: KpiThresholdBand<number | string> = {
      label: "",
      // The author chooses the colour, and a status if the band needs one.
      color: "",
      min: boundary,
      max: last.max === null ? null : addKpiDecimal(boundary, increment),
    };
    updateMeta({ bands: [...bands.slice(0, -1), { ...last, max: boundary }, newBand] });
    onBandsCustomized?.(true);
  }

  function removeBand(index: number) {
    if (bands.length <= 2) return;
    const updated = bands.filter((_, i) => i !== index);
    if (index === 0) {
      updated[0] = { ...updated[0], min: bands[0].min };
    } else {
      updated[index - 1] = { ...updated[index - 1], max: bands[index].max };
    }
    updateMeta({ bands: updated });
    onBandsCustomized?.(true);
  }

  function moveBand(index: number, dir: -1 | 1) {
    const dest = index + dir;
    if (dest < 0 || dest >= bands.length) return;
    const originalBoundaries = bands.map((b) => ({ min: b.min, max: b.max }));
    const ordered = bands.map((b) => ({ ...b }));
    const [removed] = ordered.splice(index, 1);
    ordered.splice(dest, 0, removed);
    for (let i = 0; i < ordered.length; i++) {
      ordered[i].min = originalBoundaries[i].min;
      ordered[i].max = originalBoundaries[i].max;
    }
    updateMeta({ bands: ordered });
    onBandsCustomized?.(true);
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      {showHeading && (
        <>
          <Typography variant="subtitle2">{t("kpiBusiness.thresholdsTitle")}</Typography>
          <Typography variant="caption" color="text.secondary">
            {t("kpiBusiness.thresholdsHint")}
          </Typography>
        </>
      )}

      <FormControl size="small">
        <InputLabel id="kpi-business-evaluation-basis-label">
          {t("kpiBusiness.evaluationBasis")}
        </InputLabel>
        <Select
          labelId="kpi-business-evaluation-basis-label"
          value={evaluationType}
          label={t("kpiBusiness.evaluationBasis")}
          onChange={(e) => {
            const newType = e.target.value;
            updateMeta({ evaluation_type: newType, bands: newType === "absolute_value" ? [] : defaultBands(newType) });
            onBandsCustomized?.(false);
          }}
        >
          {direction !== "closer_is_better" && (
            <MenuItem value="absolute_value">
              {t("kpiBusiness.evaluationBasisValue")}
            </MenuItem>
          )}
          <MenuItem value="percentage_of_target">
            {t("kpiBusiness.evaluationBasisTargetPct")}
          </MenuItem>
          {/* F-017-16: variance / statistical / percentile evaluation types are
              now reachable from the UI (variance fixed by F-017-02; z_score and
              percentile_rank fixed by F-017-03). */}
          <MenuItem value="absolute_variance">
            {t("kpiBusiness.evaluationBasisAbsVariance")}
          </MenuItem>
          <MenuItem value="percentage_variance">
            {t("kpiBusiness.evaluationBasisPctVariance")}
          </MenuItem>
          <MenuItem value="z_score">
            {t("kpiBusiness.evaluationBasisZScore")}
          </MenuItem>
          <MenuItem value="percentile_rank">
            {t("kpiBusiness.evaluationBasisPercentile")}
          </MenuItem>
        </Select>
      </FormControl>

      {/* F-017-16: percentile_rank ranks the value against peers grouped by this
          dimension (presentation_meta.peer_dimension, consumed server-side). */}
      {evaluationType === "percentile_rank" && (
        <TextField
          size="small"
          label={t("kpiBusiness.peerDimension")}
          helperText={t("kpiBusiness.peerDimensionHint")}
          value={m.peer_dimension ?? ""}
          onChange={(e) => updateMeta({ peer_dimension: e.target.value })}
        />
      )}

      {/* F-017-08: z_score needs snapshot history, which only exists when the
          KPI has a snapshot schedule — surface it so save is not a surprise 400. */}
      {evaluationType === "z_score" && (
        <Typography variant="caption" color="text.secondary">
          {t("kpiBusiness.zScoreSnapshotHint")}
        </Typography>
      )}

      {needsAbsoluteDefaults && (!currentAbsoluteDefaults?.bands || dynamicTarget) && (
        <Typography variant="caption" color="text.secondary" role="status">
          {currentAbsoluteDefaults?.bands === null
            ? t("kpiBusiness.absoluteBandsUnavailable")
            : !currentAbsoluteDefaults
              ? t("kpiBusiness.absoluteBandsLoading")
              : dynamicTarget ? t("kpiBusiness.absoluteBandsDynamic") : null}
        </Typography>
      )}

      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        {bands.map((band, idx) => (
          <Box key={idx} sx={{ display: "flex", gap: 1, alignItems: "center" }}>
            <Tooltip title={t("kpis.wizard.v2.pickColor")}>
              <Box
                onClick={(e) => { setPickerBandIdx(idx); setPickerAnchor(e.currentTarget); }}
                sx={{
                  width: 28,
                  height: 28,
                  borderRadius: "4px",
                  backgroundColor: band.color,
                  border: "1px solid rgba(0,0,0,0.12)",
                  flexShrink: 0,
                  cursor: "pointer",
                  "&:hover": { boxShadow: "0 0 0 2px rgba(0,0,0,0.25)" },
                }}
              />
            </Tooltip>
            <TextField
              size="small"
              label={t("kpis.wizard.v2.bandLabel")}
              value={band.label}
              onChange={(e) => updateBand(idx, { label: e.target.value })}
              sx={{ flex: 2 }}
            />
            <TextField
              select
              size="small"
              label={t("kpis.wizard.v2.bandStatus")}
              value={band.status ?? ""}
              onChange={(e) => setBandStatus(idx, String(e.target.value))}
              SelectProps={{ displayEmpty: true }}
              InputLabelProps={{ shrink: true }}
              sx={{ flex: 1.4 }}
            >
              <MenuItem value="">{t("kpiScorecard.statusNone")}</MenuItem>
              <MenuItem value={-1}>{t("kpiScorecard.statusPoor")}</MenuItem>
              <MenuItem value={0}>{t("kpiScorecard.statusWarning")}</MenuItem>
              <MenuItem value={1}>{t("kpiScorecard.statusGood")}</MenuItem>
            </TextField>
            <BoundaryInput
              label={t("kpis.wizard.v2.bandMin")}
              value={band.min}
              percentage={percentOfTarget}
              onChange={(min) => updateBand(idx, { min })}
            />
            <BoundaryInput
              label={t("kpis.wizard.v2.bandMax")}
              value={band.max}
              percentage={percentOfTarget}
              onChange={(max) => updateBand(idx, { max })}
            />
            <IconButton
              size="small"
              onClick={() => moveBand(idx, -1)}
              disabled={idx === 0}
              aria-label={t("kpis.wizard.v2.moveBandUp")}
            >
              <ArrowUpwardIcon fontSize="small" />
            </IconButton>
            <IconButton
              size="small"
              onClick={() => moveBand(idx, 1)}
              disabled={idx === bands.length - 1}
              aria-label={t("kpis.wizard.v2.moveBandDown")}
            >
              <ArrowDownwardIcon fontSize="small" />
            </IconButton>
            <IconButton
              size="small"
              onClick={() => removeBand(idx)}
              disabled={bands.length <= 2}
              aria-label={t("kpis.wizard.v2.removeBand")}
            >
              <DeleteIcon fontSize="small" />
            </IconButton>
          </Box>
        ))}
      </Box>

      <Button
        size="small"
        startIcon={<AddIcon />}
        onClick={addBand}
        disabled={!bands.length || bands.length >= 5}
        sx={{ alignSelf: "flex-start" }}
      >
        {t("kpis.wizard.v2.addBand")}
      </Button>

      {canConvertSavedBands && (
        <Button size="small" onClick={() => setConfirmConversion(true)} sx={{ alignSelf: "flex-start" }}>
          {t("kpiBusiness.convertSavedPercentages")}
        </Button>
      )}
      <Dialog
        open={canConvertSavedBands && confirmConversion}
        onClose={() => setConfirmConversion(false)}
        aria-labelledby={conversionTitleId}
        aria-describedby={conversionDescriptionId}
      >
        <DialogTitle id={conversionTitleId}>{t("kpiBusiness.convertSavedPercentages")}</DialogTitle>
        <DialogContent>
          <DialogContentText id={conversionDescriptionId}>
            {t("kpiBusiness.convertSavedPercentagesHint")}
            {canRepairLegacyPreset && ` ${t("kpiBusiness.repairLegacyPercentagePresetHint")}`}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button autoFocus onClick={() => setConfirmConversion(false)}>{t("common.cancel")}</Button>
          <Button onClick={() => convertSavedBands(false)}>{t("kpiBusiness.applyPercentageConversion")}</Button>
          {canRepairLegacyPreset && (
            <Button onClick={() => convertSavedBands(true)}>{t("kpiBusiness.repairLegacyPercentagePreset")}</Button>
          )}
        </DialogActions>
      </Dialog>

      <FormControlLabel
        control={
          <Switch
            size="small"
            checked={colorblind}
            onChange={(e) => updateMeta({ colorblind: e.target.checked })}
          />
        }
        label={t("kpis.wizard.v2.colorblindMode")}
      />

      <ColourPickerPopover
        currentColor={bands[pickerBandIdx]?.color ?? "#9E9E9E"}
        anchorEl={pickerAnchor}
        onClose={() => setPickerAnchor(null)}
        onSelect={(c) => updateBand(pickerBandIdx, { color: c })}
      />
    </Box>
  );
}
