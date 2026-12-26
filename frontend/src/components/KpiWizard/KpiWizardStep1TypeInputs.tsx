/**
 * KPI Wizard Step 1 — KPI type selection and measure inputs.
 *
 * The user picks one of the canonical KPI types, then fills in
 * the type-specific measure inputs (value, goal/denominator, etc.).
 *
 * When a template expression is active, a measure-mapping section is
 * shown instead so the user can bind template placeholders to real
 * model measures.
 */
import {
  Alert,
  Box,
  FormControl,
  FormHelperText,
  InputLabel,
  MenuItem,
  Select,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import type { Measure } from "../../api/types";
import type { KpiWizardFormState } from "./types";
import { COMPOSITE_KPI_TYPE_OPTION, KPI_TYPE_OPTIONS } from "./types";
import {
  measureInputs,
  movingWindowInputs,
  growthRateInputs,
} from "./expressionBuilder";

interface Props {
  form: KpiWizardFormState;
  onChange: (patch: Partial<KpiWizardFormState>) => void;
  measures: Measure[];
  measureReasons?: Record<string, string>;
  generatedExpression: string;
  expressionCleared?: boolean;
  /** Current selection for each original placeholder, empty when unresolved. */
  templateMapping: Record<string, string>;
  onTemplateMappingChange: (name: string, id: string) => void;
  /** Offer the composite type: only when editing an existing composite KPI. */
  offerComposite?: boolean;
}

export default function KpiWizardStep1TypeInputs({
  form,
  onChange,
  measures,
  measureReasons = {},
  generatedExpression,
  expressionCleared,
  templateMapping,
  onTemplateMappingChange,
  offerComposite = false,
}: Props) {
  const t = useT();
  const typeOptions = offerComposite ? [...KPI_TYPE_OPTIONS, COMPOSITE_KPI_TYPE_OPTION] : KPI_TYPE_OPTIONS;

  const templateRefs = Object.keys(templateMapping);
  const isTemplateMode = templateRefs.length > 0;
  const customWindow = form.kpi_type === "moving_window" && !!form.expression && !movingWindowInputs(form.expression);
  const customGrowth = form.kpi_type === "growth_rate" && !!form.expression && !growthRateInputs(form.expression);
  const customMeasureExpression = (
    form.kpi_type === "simple_measure" || form.kpi_type === "ratio" || form.kpi_type === "variance"
  ) && !!form.expression && !measureInputs(form.kpi_type, form.expression);

  const allMapped = templateRefs.every(name => templateMapping[name] && !measureReasons[templateMapping[name]]);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
      <Typography variant="h6">{t("kpis.wizard.v2.typeTitle")}</Typography>
      <Typography variant="body2" color="text.secondary">
        {t("kpis.wizard.v2.typeSubtitle")}
      </Typography>

      {/* KPI type selector */}
      <FormControl fullWidth size="small">
        <InputLabel>{t("kpis.wizard.v2.kpiTypeLabel")}</InputLabel>
        <Select inputProps={{ "aria-label": t("kpis.wizard.v2.kpiTypeLabel") }}
          value={form.kpi_type}
          label={t("kpis.wizard.v2.kpiTypeLabel")}
          onChange={(e) => onChange({ kpi_type: e.target.value as KpiWizardFormState["kpi_type"] })}
        >
          {typeOptions.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              <Box>
                <Typography variant="body2">{t(opt.labelKey)}</Typography>
                <Typography variant="caption" color="text.secondary">
                  {t(opt.descKey)}
                </Typography>
              </Box>
            </MenuItem>
          ))}
        </Select>
        {!offerComposite && (
          <FormHelperText>{t("kpis.wizard.v2.compositeInGuidedBuilder")}</FormHelperText>
        )}
      </FormControl>

      {/* Template measure mapping (shown when template is active) */}
      {isTemplateMode && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
          <Typography variant="subtitle2">
            {t("kpis.wizard.v2.mapMeasures")}
          </Typography>
          <Typography variant="body2" color="text.secondary">
            {t("kpis.wizard.v2.mapMeasuresHelp")}
          </Typography>
          {templateRefs.map((refName) => (
            <Box key={refName} sx={{ display: "flex", gap: 1.5, alignItems: "center" }}>
              <TextField
                size="small"
                label={t("kpis.wizard.v2.templateMeasure")}
                value={refName}
                InputProps={{ readOnly: true }}
                sx={{ flex: 1, "& .MuiInputBase-input": { fontFamily: "monospace", fontSize: 13 } }}
              />
              <FormControl size="small" sx={{ flex: 1 }}>
                <InputLabel>{t("kpis.wizard.v2.yourMeasure")}</InputLabel>
                <Select inputProps={{ "aria-label": t("kpis.wizard.v2.yourMeasure") }}
                  value={templateMapping[refName]}
                  label={t("kpis.wizard.v2.yourMeasure")}
                  onChange={(e) => onTemplateMappingChange(refName, e.target.value)}
                >
                  <MenuItem value="">{t("kpis.none")}</MenuItem>
                  {measures.map((m) => (
                    <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                      {m.display_name || m.name}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
            </Box>
          ))}
          {!allMapped && (
            <Alert severity="info" sx={{ mt: 0.5 }}>
              {t("kpis.wizard.v2.mapMeasuresIncomplete")}
            </Alert>
          )}
        </Box>
      )}

      {/* Type-specific inputs (hidden in template mode) */}
      {!isTemplateMode && (form.kpi_type === "simple_measure" || form.kpi_type === "growth_rate" || form.kpi_type === "moving_window") && (
        <FormControl fullWidth size="small">
          <InputLabel id="kpi-primary-measure-label">{t("kpis.wizard.v2.valueMeasure")}</InputLabel>
          <Select inputProps={{ "aria-label": t("kpis.wizard.v2.valueMeasure") }}
            labelId="kpi-primary-measure-label"
            value={form.primaryMeasure}
            label={t("kpis.wizard.v2.valueMeasure")}
            disabled={customWindow || customGrowth || customMeasureExpression}
            onChange={(e) => onChange({ primaryMeasure: e.target.value })}
          >
            <MenuItem value="">{t("kpis.none")}</MenuItem>
            {measures.map((m) => (
              <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                {m.display_name || m.name}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      )}

      {!isTemplateMode && form.kpi_type === "ratio" && (
        <>
          <FormControl fullWidth size="small">
            <InputLabel>{t("kpis.wizard.v2.numerator")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpis.wizard.v2.numerator") }}
              value={form.primaryMeasure}
              label={t("kpis.wizard.v2.numerator")}
              disabled={customMeasureExpression}
              onChange={(e) => onChange({ primaryMeasure: e.target.value })}
            >
              <MenuItem value="">{t("kpis.none")}</MenuItem>
              {measures.map((m) => (
                <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                  {m.display_name || m.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth size="small">
            <InputLabel>{t("kpis.wizard.v2.denominator")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpis.wizard.v2.denominator") }}
              value={form.secondaryMeasure}
              label={t("kpis.wizard.v2.denominator")}
              disabled={customMeasureExpression}
              onChange={(e) => onChange({ secondaryMeasure: e.target.value })}
            >
              <MenuItem value="">{t("kpis.none")}</MenuItem>
              {measures.map((m) => (
                <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                  {m.display_name || m.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
        </>
      )}

      {!isTemplateMode && form.kpi_type === "variance" && (
        <>
          <FormControl fullWidth size="small">
            <InputLabel>{t("kpis.wizard.v2.valueMeasure")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpis.wizard.v2.valueMeasure") }}
              value={form.primaryMeasure}
              label={t("kpis.wizard.v2.valueMeasure")}
              disabled={customMeasureExpression}
              onChange={(e) => onChange({ primaryMeasure: e.target.value })}
            >
              <MenuItem value="">{t("kpis.none")}</MenuItem>
              {measures.map((m) => (
                <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                  {m.display_name || m.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth size="small">
            <InputLabel>{t("kpis.wizard.v2.comparisonMeasure")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpis.wizard.v2.comparisonMeasure") }}
              value={form.secondaryMeasure}
              label={t("kpis.wizard.v2.comparisonMeasure")}
              disabled={customMeasureExpression}
              onChange={(e) => onChange({ secondaryMeasure: e.target.value })}
            >
              <MenuItem value="">{t("kpis.none")}</MenuItem>
              {measures.map((m) => (
                <MenuItem key={m.id} value={m.id} disabled={!!measureReasons[m.id]} title={measureReasons[m.id]}>
                  {m.display_name || m.name}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
        </>
      )}

      {!isTemplateMode && (form.kpi_type === "growth_rate" || form.kpi_type === "moving_window") && (
        <FormControl fullWidth size="small">
          <InputLabel id="kpi-calculation-grain-label">{t("kpis.wizard.v2.periodGrain")}</InputLabel>
          <Select inputProps={{ "aria-label": t("kpis.wizard.v2.periodGrain") }}
            labelId="kpi-calculation-grain-label"
            value={form.calculation_grain}
            label={t("kpis.wizard.v2.periodGrain")}
            disabled={customWindow || customGrowth || (!!form.expression && !form.primaryMeasure)}
            onChange={(e) => onChange({ calculation_grain: e.target.value })}
          >
            <MenuItem value="day">{t("kpis.wizard.v2.periodDay")}</MenuItem>
            <MenuItem value="week">{t("kpis.wizard.v2.periodWeek")}</MenuItem>
            <MenuItem value="month">{t("kpis.wizard.v2.periodMonth")}</MenuItem>
            <MenuItem value="quarter">{t("kpis.wizard.v2.periodQuarter")}</MenuItem>
            <MenuItem value="year">{t("kpis.wizard.v2.periodYear")}</MenuItem>
          </Select>
        </FormControl>
      )}

      {!isTemplateMode && form.kpi_type === "moving_window" && (
        <TextField
          size="small"
          fullWidth
          label={t("kpis.wizard.v2.windowSize")}
          type="number"
          value={form.window_size}
          disabled={customWindow || (!!form.expression && !form.primaryMeasure)}
          helperText={customWindow ? t("kpis.wizard.v2.customWindowHelp") : undefined}
          onChange={(e) => onChange({ window_size: e.target.value })}
          inputProps={{ min: 2, max: 52 }}
        />
      )}

      {!isTemplateMode && customMeasureExpression && (
        <FormHelperText>{t("kpis.wizard.v2.customWindowHelp")}</FormHelperText>
      )}

      {/* Generated expression preview */}
      {(generatedExpression || expressionCleared) && (
        <Box sx={{ mt: 1 }}>
          <Typography variant="caption" color="text.secondary">
            {t("kpis.wizard.v2.expressionLabel")}
          </Typography>
          <TextField
            size="small"
            fullWidth
            multiline
            minRows={1}
            maxRows={3}
            value={generatedExpression}
            inputProps={{ "aria-label": t("kpis.wizard.v2.expressionLabel") }}
            onChange={(e) => onChange({ expression: e.target.value })}
            sx={{ fontFamily: "monospace", fontSize: 13, mt: 0.5 }}
          />
          <FormHelperText>{t("kpis.wizard.v2.expressionHelp")}</FormHelperText>
        </Box>
      )}
    </Box>
  );
}
