/**
 * KPI Wizard Step 5 — Review, validation, and governance.
 *
 * Shows a summary of all wizard inputs, live expression validation,
 * and the lifecycle section supplied by the wizard for existing KPIs.
 */
import type { ReactNode } from "react";
import {
  Alert,
  Box,
  Card,
  CardContent,
  Chip,
  CircularProgress,
  Divider,
  Stack,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { displayKpiBandBoundary } from "../../utils/kpiDecimal";
import type { Kpi, KpiValidationResponse } from "../../api/types";
import type { KpiWizardFormState } from "./types";

interface Props {
  form: KpiWizardFormState;
  kpis: Kpi[];
  generatedExpression: string;
  generatedTargetExpression: string;
  validation: KpiValidationResponse | null;
  validationLoading: boolean;
  children?: ReactNode;
}

export default function KpiWizardStep5Review({
  form,
  kpis,
  generatedExpression,
  generatedTargetExpression,
  validation,
  validationLoading,
  children,
}: Props) {
  const t = useT();

  const bands = form.presentation_meta?.bands ?? [];
  const percentOfTarget = (form.presentation_meta?.evaluation_type ?? "percentage_of_target") === "percentage_of_target";

  function boundaryLabel(value: number | string | null, unbounded: string) {
    if (value == null) return t(unbounded);
    const displayed = displayKpiBandBoundary(value, percentOfTarget);
    return percentOfTarget ? `${displayed}%` : displayed;
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
      <Typography variant="h6">{t("kpis.wizard.v2.reviewTitle")}</Typography>

      {/* Summary card */}
      <Card variant="outlined">
        <CardContent>
          <Typography variant="subtitle2">
            <bdi>{form.display_name || form.name || t("kpis.wizard.v2.unnamed")}</bdi>
          </Typography>
          {form.description && (
            <Typography variant="body2" color="text.secondary" mt={0.5}>
              <bdi>{form.description}</bdi>
            </Typography>
          )}

          <Divider sx={{ my: 1.5 }} />

          {/* Type & expression */}
          <Stack spacing={0.5}>
            <Typography variant="caption" fontWeight={600} sx={{ textTransform: "uppercase" }}>
              {t("kpis.wizard.v2.stepType")}
            </Typography>
            <Typography variant="body2">
              {form.kpi_type ? t(`kpis.wizard.v2.type${form.kpi_type.charAt(0).toUpperCase() + form.kpi_type.slice(1).replace(/_([a-z])/g, (_, c: string) => c.toUpperCase())}`) : "\u2014"}
            </Typography>
            {generatedExpression && (
              <Typography variant="body2" fontFamily="monospace" sx={{ fontSize: 12, bgcolor: "action.hover", p: 1, borderRadius: 1 }}>
                <bdi>{generatedExpression}</bdi>
              </Typography>
            )}
          </Stack>

          <Divider sx={{ my: 1.5 }} />

          {/* Target & direction */}
          <Stack spacing={0.5}>
            <Typography variant="caption" fontWeight={600} sx={{ textTransform: "uppercase" }}>
              {t("kpis.wizard.v2.stepTarget")}
            </Typography>
            <Box display="flex" gap={2} flexWrap="wrap">
              <Typography variant="body2">
                {t("kpis.wizard.v2.targetType")}: {form.target_type ? t(`kpis.targetType${form.target_type.charAt(0).toUpperCase() + form.target_type.slice(1).replace(/_([a-z])/g, (_, c: string) => c.toUpperCase())}`) : t("kpis.none")}
              </Typography>
              <Typography variant="body2">
                {t("kpis.wizard.v2.direction")}: {t(`kpis.direction${form.direction.replace(/_([a-z])/g, (_, c: string) => c.toUpperCase()).replace(/^[a-z]/, (c) => c.toUpperCase())}`)}
              </Typography>
            </Box>
            {generatedTargetExpression && (
              <Typography variant="body2" fontFamily="monospace" sx={{ fontSize: 12, bgcolor: "action.hover", p: 1, borderRadius: 1 }}>
                <bdi>{generatedTargetExpression}</bdi>
              </Typography>
            )}
          </Stack>

          <Divider sx={{ my: 1.5 }} />

          {/* Thresholds */}
          <Stack spacing={0.5}>
            <Typography variant="caption" fontWeight={600} sx={{ textTransform: "uppercase" }}>
              {t("kpis.wizard.v2.stepThresholds")}
            </Typography>
            {bands.length > 0 ? (
              <Box display="flex" gap={0.5} flexWrap="wrap">
                {bands.map((band, i) => (
                  <Chip
                    key={i}
                    size="small"
                    label={<>{t(band.label)}: <bdi>{boundaryLabel(band.min, "kpis.wizard.v2.unboundedMin")}</bdi> {"\u2013"} <bdi>{boundaryLabel(band.max, "kpis.wizard.v2.unboundedMax")}</bdi></>}
                    sx={{
                      bgcolor: band.color,
                      color: "#fff",
                      fontWeight: 500,
                    }}
                  />
                ))}
              </Box>
            ) : (
              <Typography variant="body2" color="text.secondary">
                {t("kpis.wizard.v2.defaultThresholds")}
              </Typography>
            )}
          </Stack>

          <Divider sx={{ my: 1.5 }} />

          {/* Display settings */}
          <Stack spacing={0.5}>
            <Typography variant="caption" fontWeight={600} sx={{ textTransform: "uppercase" }}>
              {t("kpis.wizard.v2.stepDisplay")}
            </Typography>
            <Box display="flex" gap={2} flexWrap="wrap">
              {form.format_token && (
                <Typography variant="body2">
                  {t("kpis.wizard.v2.formatToken")}: <bdi>{form.format_token}</bdi>
                </Typography>
              )}
              {form.unit_label && (
                <Typography variant="body2">
                  {t("kpis.wizard.v2.unitLabel")}: <bdi>{form.unit_label}</bdi>
                </Typography>
              )}
              {form.display_folder && (
                <Typography variant="body2">
                  {t("kpis.displayFolder")}: {form.display_folder}
                </Typography>
              )}
              {form.parent_kpi_id && (
                <Typography variant="body2">
                  {t("kpis.parentKpi")}: {kpis.find((k) => k.id === form.parent_kpi_id)?.display_name ?? form.parent_kpi_id}
                </Typography>
              )}
            </Box>
          </Stack>
        </CardContent>
      </Card>

      {/* Validation results */}
      <Box>
        <Typography variant="subtitle2" mb={1}>
          {t("kpis.wizard.v2.validationTitle")}
        </Typography>
        {validationLoading && <CircularProgress size={20} />}
        {validation && !validationLoading && (
          <Alert severity={validation.valid ? "success" : "error"} sx={{ mb: 1 }}>
            {validation.valid
              ? t("kpis.wizard.v2.validationPass")
              : t("kpis.wizard.v2.validationFail")}
          </Alert>
        )}
        {validation &&
          !validationLoading &&
          (validation.requires_time_dimension || validation.has_time_intelligence) &&
          !form.time_dimension_id && (
            <Alert severity="warning" sx={{ mb: 1 }}>
              {t("kpis.wizard.v2.timeDimensionRequired")}
            </Alert>
          )}
        {validation && (validation.errors.length > 0 || validation.warnings.length > 0) && (
          <Stack spacing={0.5}>
            {validation.errors.map((d, i) => (
              <Alert key={`e-${i}`} severity="error" sx={{ py: 0 }}>
                {d.message}
                {d.suggestion && (
                  <Typography variant="caption" display="block" color="text.secondary">
                    {d.suggestion}
                  </Typography>
                )}
              </Alert>
            ))}
            {validation.warnings.map((d, i) => (
              <Alert key={`w-${i}`} severity="warning" sx={{ py: 0 }}>
                {d.message}
                {d.suggestion && (
                  <Typography variant="caption" display="block" color="text.secondary">
                    {d.suggestion}
                  </Typography>
                )}
              </Alert>
            ))}
          </Stack>
        )}
        {!validation && !validationLoading && (
          <Typography variant="body2" color="text.secondary">
            {t("kpis.wizard.v2.validationPending")}
          </Typography>
        )}
      </Box>

      {children}
    </Box>
  );
}
