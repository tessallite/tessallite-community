import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  Chip,
  Divider,
  Drawer,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import CloseIcon from "@mui/icons-material/Close";
import { useT } from "../../../../i18n";
import { formatMeasureValue } from "../../../../api/measureFormat";
import type { Dimension, DrillThroughFilter, Measure, FieldSurfaceScope } from "../../../../api/types";
import type { DrillContext } from "../types";
import { resolveReferencedMeasures } from "./calcExpression";
import DrillMiniPanel from "./DrillMiniPanel";
import DrawerExpandButton from "../../../DrawerExpandButton";
import { memberCaptionText } from "../pivot";

type Props = {
  open: boolean;
  context: DrillContext | null;
  rowDims: Dimension[];
  colDims: Dimension[];
  allMeasures: Measure[];
  captions?: ReadonlyMap<string, string>;
  personaId?: string | null;
  scope?: FieldSurfaceScope;
  scopeReady?: boolean;
  disabledMeasureReasons?: Record<string, string>;
  // F-019-03: active-slicer predicates forwarded to each mini panel.
  filters?: DrillThroughFilter[];
  // Bug-6278: Force Live forwarded so decomposition mini-drills also pin to
  // source data instead of being silently served from an aggregate/pocket.
  forceLive?: boolean;
  // Bug-7189 / Bug-6660: the model's currency (Model.display_currency).
  currency?: string | null;
  onClose: () => void;
};

export default function CalcDrillThroughDrawer({
  open,
  context,
  rowDims,
  colDims,
  allMeasures,
  captions,
  personaId,
  scope,
  scopeReady,
  disabledMeasureReasons,
  filters,
  forceLive,
  currency,
  onClose,
}: Props) {
  const t = useT();
  const memberLabels = { nullLabel: t("pivot.nullValue"), emptyLabel: t("pivot.emptyValue") };
  const [expanded, setExpanded] = useState(false);
  const calcMeasure = context?.measure ?? null;

  const { resolved, unresolvedNames } = useMemo(() => {
    if (!calcMeasure) return { resolved: [] as Measure[], unresolvedNames: [] as string[] };
    return resolveReferencedMeasures(calcMeasure.referenced_measure_names ?? [], allMeasures);
  }, [calcMeasure, allMeasures]);

  const cellValueText = useMemo(() => {
    if (!calcMeasure || !context) return "";
    // F-019-06: read the CLICKED calc measure's own (alias-keyed) value, not
    // the first column measure's value (coord.measureValue). When the calc
    // column is not first, the old lookup showed a different measure's number
    // directly above this measure's formula — a visibly wrong "Formula value".
    const v =
      context.coord.measureValues?.[calcMeasure.name] ??
      context.coord.measureValue;
    if (v === null || v === undefined) return "—";
    return formatMeasureValue(v, calcMeasure.format, currency, calcMeasure.format_presentation?.sections);
  }, [calcMeasure, context, currency]);

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      sx={{ zIndex: (t) => t.zIndex.drawer + 3 }}
      PaperProps={{ sx: { width: expanded ? "100vw" : { xs: "100%", sm: 780 }, maxWidth: "100vw" } }}
    >
      <Box sx={{ p: 2, display: "flex", flexDirection: "column", height: "100%", gap: 1 }}>
        <Stack direction="row" alignItems="center" justifyContent="space-between">
          <Typography variant="subtitle1">
            {t("calcDrill.title", { name: calcMeasure?.display_name ?? "" })}
          </Typography>
          <Box sx={{ display: "flex", alignItems: "center", flexShrink: 0 }}>
            <DrawerExpandButton expanded={expanded} onToggle={() => setExpanded((v) => !v)} />
            <IconButton size="small" onClick={onClose} aria-label={t("calcDrill.closeAriaLabel")}>
              <CloseIcon fontSize="small" />
            </IconButton>
          </Box>
        </Stack>

        {context && calcMeasure && (context.coord.rowKey.length > 0 || context.coord.colKey.length > 0) && (
          <Stack direction="row" spacing={0.5} sx={{ flexWrap: "wrap" }}>
            {/* Bug-7282: use business display names, matching the DrillThroughPanel fix (Bug-6285). */}
            {rowDims.slice(0, context.coord.rowKey.length).map((d, i) => (
              <Chip key={`r-${d.id}`} size="small" label={<bdi>{`${d.display_name || d.name} = ${memberCaptionText(context.coord.rowKey[i], memberLabels)}`}</bdi>} />
            ))}
            {colDims.slice(0, context.coord.colKey.length).map((d, i) => (
              <Chip key={`c-${d.id}`} size="small" label={<bdi>{`${d.display_name || d.name} = ${memberCaptionText(context.coord.colKey[i], memberLabels)}`}</bdi>} />
            ))}
          </Stack>
        )}

        {calcMeasure && (
          <Box sx={{ p: 1, bgcolor: "action.hover", borderRadius: 1 }}>
            <Stack direction="row" alignItems="baseline" spacing={2}>
              <Typography variant="caption" color="text.secondary">
                {t("calcDrill.formulaValue")}
              </Typography>
              <Typography variant="h6" sx={{ fontFamily: "monospace" }}>
                <bdi>{cellValueText}</bdi>
              </Typography>
            </Stack>
            {calcMeasure.expression && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ fontFamily: "monospace", display: "block", mt: 0.5 }}
              >
                <bdi>{calcMeasure.expression}</bdi>
              </Typography>
            )}
          </Box>
        )}

        {unresolvedNames.length > 0 && (
          <Alert severity="warning">
            {t("calcDrill.unknownMeasures", { names: unresolvedNames.join(", ") })}
          </Alert>
        )}

        {calcMeasure && resolved.length === 0 && unresolvedNames.length === 0 && (
          <Alert severity="info">
            {t("calcDrill.noReferences")}
          </Alert>
        )}

        <Divider />

        <Box sx={{ flexGrow: 1, overflow: "auto", display: "flex", flexDirection: "column", gap: 1.5 }}>
          {context &&
            resolved.map((m) => (
              <DrillMiniPanel
                key={m.id}
                measure={m}
                captions={captions}
                coord={context.coord}
                rowDims={rowDims}
                colDims={colDims}
                personaId={personaId}
                scope={scope}
                scopeReady={scopeReady}
                disabledReason={disabledMeasureReasons?.[m.id]}
                filters={filters}
                forceLive={forceLive}
              />
            ))}
        </Box>
      </Box>
    </Drawer>
  );
}
