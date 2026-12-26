import { useState } from "react";
import {
  Button,
  FormControl,
  IconButton,
  Menu,
  MenuItem,
  Select,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import CloseIcon from "@mui/icons-material/Close";
import KeyboardArrowUpIcon from "@mui/icons-material/KeyboardArrowUp";
import KeyboardArrowDownIcon from "@mui/icons-material/KeyboardArrowDown";
import TuneIcon from "@mui/icons-material/Tune";
import type { Dimension, Measure, MeasureFormatToken } from "../../../../api/types";
import DimChipList from "./DimChipList";
import MeasureInfoPopover, { type MeasureGlossaryInfo } from "./MeasureInfoPopover";
import ExecutionModeDialog, { type ExecutionMode } from "./ExecutionModeDialog";
import FormatPopover from "./FormatPopover";
import { AGG_OPTIONS, RECORD_COUNT_ID, aggregationFixedByModel, selectedAggregation, type MeasureSel } from "../measureColumns";
import { useT } from "../../../../i18n";
import { isCalculatedMeasure } from "@tessallite/shared-ui/utils/measureKind";

type Props = {
  maxRowDims: number;
  maxColumnDims: number;
  formats: ReadonlyMap<MeasureSel, MeasureFormatToken | null>;
  onFormatChange: (selection: MeasureSel, token: MeasureFormatToken | null) => void;
  // Available base measures (already includes the synthetic Record Count).
  measures: Measure[];
  // Bug-8102: approved glossary definition/synonyms keyed by measure id, for
  // the contextual measure-info popover. Optional — the popover falls back to
  // the measure's own description when a glossary entry is absent.
  glossaryByMeasureId?: Map<string, MeasureGlossaryInfo>;
  dimensions: Dimension[];
  selections: MeasureSel[];
  rowDimIds: string[];
  colDimIds: string[];
  executing: boolean;
  forceLive: boolean;
  runDisabled: boolean;
  disabledDimensionReasons?: Record<string, string>;
  disabledMeasureReasons?: Record<string, string>;
  contextKey?: string;
  onSelectionsChange: (next: MeasureSel[], editedIndex?: number) => void;
  onRowDimsChange: (ids: string[]) => void;
  onColDimsChange: (ids: string[]) => void;
  onForceLiveChange: (v: boolean) => void;
  onRun: () => void;
  hideRunButton?: boolean;
};

export default function PickerBar({
  maxRowDims,
  maxColumnDims,
  formats,
  onFormatChange,
  measures,
  glossaryByMeasureId,
  dimensions,
  selections,
  rowDimIds,
  colDimIds,
  executing,
  forceLive,
  runDisabled,
  disabledDimensionReasons = {},
  disabledMeasureReasons = {},
  contextKey,
  onSelectionsChange,
  onRowDimsChange,
  onColDimsChange,
  onForceLiveChange,
  onRun,
  hideRunButton = false,
}: Props) {
  const t = useT();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [addAnchor, setAddAnchor] = useState<HTMLElement | null>(null);
  const mode: ExecutionMode = forceLive ? "force_live" : "auto";

  const measuresById = new Map(measures.map((m) => [m.id, m]));

  function addMeasure(base: Measure) {
    if (disabledMeasureReasons[base.id]) return;
    const agg = selectedAggregation({ measureId: base.id, agg: "" }, base);
    onSelectionsChange([...selections, { measureId: base.id, agg }]);
    setAddAnchor(null);
  }

  function setAgg(idx: number, agg: string) {
    if (disabledMeasureReasons[selections[idx]?.measureId]) return;
    const next = selections.map((s, i) => (i === idx ? { ...s, agg } : s));
    onSelectionsChange(next, idx);
  }

  function moveSelection(from: number, to: number) {
    if (to < 0 || to >= selections.length || disabledMeasureReasons[selections[from]?.measureId] ||
      disabledMeasureReasons[selections[to]?.measureId]) return;
    const next = [...selections];
    const [item] = next.splice(from, 1);
    next.splice(to, 0, item);
    onSelectionsChange(next);
  }

  function removeSelection(idx: number) {
    onSelectionsChange(selections.filter((_, i) => i !== idx));
  }

  return (
    <Stack spacing={0.75}>
      {/* Measures: add control + plain-text selected rows */}
      <Stack spacing={0.5}>
        <Stack direction="row" spacing={0.75} sx={{ alignItems: "center", flexWrap: "wrap" }}>
          <Typography variant="caption" sx={{ fontWeight: 700, color: "text.secondary", mr: 0.5 }}>
            {t("pickerBar.measuresLabel")}:
          </Typography>
          {selections.length === 0 && (
            <Typography variant="caption" color="text.secondary">
              {t("pickerBar.none")}
            </Typography>
          )}
          <Button
            size="small"
            variant="outlined"
            startIcon={<AddIcon fontSize="small" />}
            disabled={measures.length === 0}
            onClick={(e) => setAddAnchor(e.currentTarget)}
            sx={{ py: 0.1, minWidth: 0 }}
          >
            {t("pickerBar.addMeasure")}
          </Button>
          <Menu
            anchorEl={addAnchor}
            open={Boolean(addAnchor)}
            onClose={() => setAddAnchor(null)}
          >
            {measures.map((m) => (
              <MenuItem key={m.id} disabled={!!disabledMeasureReasons[m.id]}
                title={disabledMeasureReasons[m.id]} onClick={() => addMeasure(m)}>
                <Stack direction="row" alignItems="center" spacing={0.75}>
                  <span>{m.display_name || m.name}</span>
                  {isCalculatedMeasure(m) && (
                    <Typography variant="caption" color="text.secondary">
                      ({t("pickerBar.formula")})
                    </Typography>
                  )}
                  {m.variant_kind && (
                    <Typography variant="caption" color="text.secondary">
                      ({m.variant_kind})
                    </Typography>
                  )}
                  <MeasureInfoPopover
                    measure={m}
                    glossary={glossaryByMeasureId?.get(m.id)}
                  />
                </Stack>
              </MenuItem>
            ))}
          </Menu>
        </Stack>

        {selections.map((sel, idx) => {
          const m = measuresById.get(sel.measureId);
          if (!m) return (
            <Stack key={`${sel.measureId}-${idx}`} direction="row" alignItems="center" spacing={0.5}>
              <Typography variant="caption">{idx + 1}. {t("pivot.unavailableField")}</Typography>
              <IconButton size="small" aria-label={t("pickerBar.remove")} onClick={() => removeSelection(idx)}>
                <CloseIcon fontSize="inherit" />
              </IconButton>
            </Stack>
          );
          const isRecordCount = m.id === RECORD_COUNT_ID;
          const isScratchpad = (m as { _scratchpad?: boolean })._scratchpad === true;
          const synthetic = isRecordCount || isScratchpad;
          const aggLocked = synthetic || aggregationFixedByModel(m);
          const disabledReason = disabledMeasureReasons[m.id];
          const currentAgg = selectedAggregation(sel, m);
          return (
            <Stack
              key={`${sel.measureId}-${idx}`}
              direction="row"
              alignItems="center"
              spacing={0.5}
              aria-disabled={!!disabledReason} title={disabledReason}
              sx={{ flexWrap: "wrap", opacity: disabledReason ? 0.45 : 1 }}
            >
              <Typography variant="caption" sx={{ minWidth: 16, color: "text.secondary" }}>
                {idx + 1}.
              </Typography>
              <Typography
                variant="caption"
                sx={{ maxWidth: 200, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
              >
                {m.display_name || m.name}
              </Typography>
              <MeasureInfoPopover
                measure={m}
                glossary={glossaryByMeasureId?.get(m.id)}
              />
              {aggLocked ? (
                <Typography variant="caption" color="text.secondary">
                  {t(`pivot.agg.${(currentAgg || "as_defined").toLowerCase()}`)}
                </Typography>
              ) : (
                <FormControl size="small" sx={{ minWidth: 96 }}>
                  <Select inputProps={{ "aria-label": t("pivot.aggregationFor", { measure: m.display_name || m.name }) }}
                    disabled={!!disabledReason}
                    value={currentAgg}
                    displayEmpty
                    onChange={(e) => setAgg(idx, e.target.value as string)}
                    sx={{ fontSize: 11, "& .MuiSelect-select": { py: 0.25 } }}
                  >
                    <MenuItem value="" sx={{ fontSize: 12 }}>{t("pivot.agg.as_defined")}</MenuItem>
                    {AGG_OPTIONS.map((agg) => (
                      <MenuItem key={agg} value={agg} sx={{ fontSize: 12 }}>
                        {t(`pivot.agg.${agg.toLowerCase()}`)}
                      </MenuItem>
                    ))}
                  </Select>
                </FormControl>
              )}
              <FormatPopover
                format={formats.has(sel) ? formats.get(sel) ?? null : m.format ?? null}
                onChange={(token) => onFormatChange(sel, token)}
                disabledReason={disabledReason} contextKey={contextKey} />
              <Tooltip title={t("pickerBar.moveUp")}>
                <span>
                  <IconButton
                    size="small"
                    disabled={idx === 0 || !!disabledReason}
                    onClick={() => moveSelection(idx, idx - 1)}
                    sx={{ width: 18, height: 18 }}
                  >
                    <KeyboardArrowUpIcon fontSize="inherit" />
                  </IconButton>
                </span>
              </Tooltip>
              <Tooltip title={t("pickerBar.moveDown")}>
                <span>
                  <IconButton aria-label={t("pickerBar.moveDown")}
                    size="small"
                    disabled={idx === selections.length - 1 || !!disabledReason}
                    onClick={() => moveSelection(idx, idx + 1)}
                    sx={{ width: 18, height: 18 }}
                  >
                    <KeyboardArrowDownIcon fontSize="inherit" />
                  </IconButton>
                </span>
              </Tooltip>
              <Tooltip title={t("pickerBar.remove")}>
                <IconButton
                  size="small"
                  onClick={() => removeSelection(idx)}
                  sx={{ width: 18, height: 18 }}
                >
                  <CloseIcon fontSize="inherit" />
                </IconButton>
              </Tooltip>
            </Stack>
          );
        })}
      </Stack>

      <Stack direction="row" spacing={2} sx={{ alignItems: "flex-start", flexWrap: "wrap" }}>
        <DimChipList
          label={t("pickerBar.rowsLabel")}
          available={dimensions}
          selectedIds={rowDimIds}
          max={maxRowDims}
          disabledReasons={disabledDimensionReasons}
          onChange={onRowDimsChange}
        />
        <DimChipList
          label={t("pickerBar.columnsLabel")}
          available={dimensions.filter((d) => !rowDimIds.includes(d.id))}
          selectedIds={colDimIds}
          max={maxColumnDims}
          disabledReasons={disabledDimensionReasons}
          onChange={onColDimsChange}
        />
      </Stack>

      <Stack direction="row" alignItems="center" gap={1}>
        <Button
          size="small"
          variant="outlined"
          startIcon={<TuneIcon fontSize="small" />}
          onClick={() => setDialogOpen(true)}
        >
          {t("pickerBar.executionMode")}
        </Button>
        {forceLive && (
          <Typography variant="caption" sx={{ fontWeight: 700, color: "warning.main" }}>
            {t("pickerBar.forceLive")}
          </Typography>
        )}
        {!hideRunButton && (
          <Button
            variant="contained"
            size="small"
            disabled={runDisabled}
            onClick={onRun}
          >
            {executing ? t("pickerBar.running") : t("pickerBar.run")}
          </Button>
        )}
      </Stack>

      <ExecutionModeDialog
        open={dialogOpen}
        value={mode}
        onChange={(m) => onForceLiveChange(m === "force_live")}
        onClose={() => setDialogOpen(false)}
      />
    </Stack>
  );
}
