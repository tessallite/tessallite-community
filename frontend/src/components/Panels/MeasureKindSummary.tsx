/**
 * The three independent properties of a measure, shown separately in the
 * measure drawer: backing, time and derivation. Read-only; each value follows
 * from the fields the drawer edits elsewhere.
 */
import { Box, Typography } from "@mui/material";
import {
  isCalculatedMeasure,
  isCompositeMeasure,
  isDerivedMeasure,
  isTimeVariantMeasure,
  isUdaBackedMeasure,
  type MeasureKindFields,
} from "@tessallite/shared-ui/utils/measureKind";
import { useT } from "../../i18n";

export type MeasureKindLabels = {
  backing: string;
  time: string;
  derivation: string;
};

/** i18n keys of the three values for a measure. */
export function measureKindLabelKeys(measure: MeasureKindFields): MeasureKindLabels {
  return {
    backing: isDerivedMeasure(measure)
      ? "measureKind.backing.derived"
      : isUdaBackedMeasure(measure)
        ? "measureKind.backing.uda"
        : "measureKind.backing.physical",
    time: isTimeVariantMeasure(measure)
      ? "measureKind.time.variant"
      : "measureKind.time.standard",
    derivation: isCalculatedMeasure(measure)
      ? "measureKind.derivation.calculated"
      : isCompositeMeasure(measure)
        ? "measureKind.derivation.composite"
        : "measureKind.derivation.plain",
  };
}

export default function MeasureKindSummary({ measure }: { measure: MeasureKindFields }) {
  const t = useT();
  const keys = measureKindLabelKeys(measure);
  const rows: [string, string][] = [
    ["measureKind.backing.label", keys.backing],
    ["measureKind.time.label", keys.time],
    ["measureKind.derivation.label", keys.derivation],
  ];
  return (
    <Box
      data-testid="measure-kind-summary"
      sx={{ display: "grid", gridTemplateColumns: "max-content 1fr", columnGap: 1.5, rowGap: 0.25, mb: 1 }}
    >
      {rows.map(([label, value]) => (
        <Box key={label} sx={{ display: "contents" }}>
          <Typography variant="caption" color="text.secondary">{t(label)}</Typography>
          <Typography variant="caption" data-testid={label}>{t(value)}</Typography>
        </Box>
      ))}
    </Box>
  );
}
