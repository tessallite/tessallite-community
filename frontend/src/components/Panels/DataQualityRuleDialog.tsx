import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { dataQualityApi } from "../../api/client";
import type { useTargetAvailability } from "../../api/hooks";
import type {
  DataQualityRuleCreate,
  DataQualityRuleType,
  DataQualitySeverity,
  DataQualityTargetType,
} from "../../api/types";
import { useT } from "../../i18n";
import { decimalForJson } from "../../utils/exactDecimal";
import { extractApiError } from "../../utils/extractApiError";
import { getRuleTypeLabel, getSeverityLabel, getTargetTypeLabel } from "../../utils/dataQualityLabels";

const RULE_TYPES: DataQualityRuleType[] = ["not_null", "unique", "range", "regex", "custom_sql"];
const TARGET_TYPES: DataQualityTargetType[] = ["dimension", "measure", "column"];
const SEVERITIES: DataQualitySeverity[] = ["info", "warn", "error"];

interface RuleFormState {
  name: string;
  target_type: DataQualityTargetType;
  target_id: string;
  rule_type: DataQualityRuleType;
  severity: DataQualitySeverity;
  is_enabled: boolean;
  block_on_failure: boolean;
  range_min: string;
  range_max: string;
  regex_pattern: string;
  custom_sql: string;
}

const EMPTY_FORM: RuleFormState = {
  name: "",
  target_type: "column",
  target_id: "",
  rule_type: "not_null",
  severity: "warn",
  is_enabled: true,
  block_on_failure: false,
  range_min: "",
  range_max: "",
  regex_pattern: "",
  custom_sql: "",
};

function buildRuleConfig(form: RuleFormState): Record<string, unknown> | null {
  if (form.rule_type === "range") {
    const cfg: Record<string, unknown> = {};
    if (form.range_min.trim()) cfg.min = decimalForJson(form.range_min);
    if (form.range_max.trim()) cfg.max = decimalForJson(form.range_max);
    return Object.keys(cfg).length > 0 ? cfg : null;
  }
  if (form.rule_type === "regex") {
    return form.regex_pattern ? { pattern: form.regex_pattern } : null;
  }
  if (form.rule_type === "custom_sql") {
    return form.custom_sql ? { sql: form.custom_sql } : null;
  }
  return null;
}

export type DataQualityFieldList = {
  names: Map<string, string>;
  isPending: boolean;
  isError: boolean;
  error: unknown;
};

interface Props {
  projectId: string;
  modelId: string;
  fields: Record<DataQualityTargetType, DataQualityFieldList>;
  availability: Pick<ReturnType<typeof useTargetAvailability>, "allows" | "assertAvailable" | "ready">;
  onClose: () => void;
  onCreated: () => void;
}

export default function DataQualityRuleDialog({ projectId, modelId, fields, availability, onClose, onCreated }: Props) {
  const t = useT();
  const [form, setForm] = useState<RuleFormState>(EMPTY_FORM);
  const isMeasure = form.target_type === "measure";
  const fieldQuery = fields[form.target_type];
  const fieldOptions = [...fieldQuery.names].filter(([id]) => availability.allows(form.target_type, id));
  const selectedField = fieldOptions.some(([id]) => id === form.target_id);

  const createRule = useMutation({
    mutationFn: () => {
      availability.assertAvailable(form.target_type, form.target_id);
      const payload: DataQualityRuleCreate = {
        name: form.name,
        target_type: form.target_type,
        target_id: form.target_id,
        rule_type: form.rule_type,
        severity: form.severity,
        is_enabled: form.is_enabled,
        block_on_failure: form.block_on_failure,
        rule_config: buildRuleConfig(form),
      };
      return dataQualityApi.create(projectId, modelId, payload);
    },
    onSuccess: onCreated,
  });

  return (
    <Dialog open onClose={createRule.isPending ? undefined : onClose} maxWidth="sm" fullWidth>
      <DialogTitle>{t("dataQuality.createDialogTitle")}</DialogTitle>
      <DialogContent>
        <Stack spacing={2} pt={1}>
          <TextField
            label={t("dataQuality.formLabelName")}
            size="small"
            value={form.name}
            onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
            fullWidth
          />

          <FormControl size="small" fullWidth>
            <InputLabel>{t("dataQuality.formLabelTargetType")}</InputLabel>
            <Select inputProps={{ "aria-label": t("dataQuality.formLabelTargetType") }}
              value={form.target_type}
              label={t("dataQuality.formLabelTargetType")}
              onChange={(e) =>
                setForm((f) => ({ ...f, target_type: e.target.value as DataQualityTargetType, target_id: "" }))
              }
            >
              {TARGET_TYPES.map((type) => (
                <MenuItem key={type} value={type}>{getTargetTypeLabel(type, t)}</MenuItem>
              ))}
            </Select>
          </FormControl>

          <FormControl size="small" fullWidth>
            <InputLabel id="data-quality-field-label">{t("dataQuality.formLabelField")}</InputLabel>
            <Select
              labelId="data-quality-field-label"
              inputProps={{ "aria-label": t("dataQuality.formLabelField") }}
              label={t("dataQuality.formLabelField")}
              value={selectedField ? form.target_id : ""}
              onChange={(e) => setForm((f) => ({ ...f, target_id: e.target.value }))}
              disabled={!availability.ready || fieldQuery.isPending || fieldQuery.isError || !fieldOptions.length}
            >
              {fieldOptions.map(([id, name]) => <MenuItem key={id} value={id}>{name}</MenuItem>)}
            </Select>
          </FormControl>
          {fieldQuery.isPending && <CircularProgress size={16} />}
          {fieldQuery.isError && (
            <Alert severity="error">{extractApiError(fieldQuery.error, t("dataQuality.loadFieldsError"))}</Alert>
          )}
          {!fieldQuery.isPending && !fieldQuery.isError && fieldOptions.length === 0 && (
            <Typography variant="body2">
              {t(availability.ready ? "dataQuality.noEligibleFields" : "workingTarget.waiting")}
            </Typography>
          )}

          <FormControl size="small" fullWidth>
            <InputLabel>{t("dataQuality.formLabelRuleType")}</InputLabel>
            <Select inputProps={{ "aria-label": t("dataQuality.formLabelRuleType") }}
              value={form.rule_type}
              label={t("dataQuality.formLabelRuleType")}
              onChange={(e) =>
                setForm((f) => ({ ...f, rule_type: e.target.value as DataQualityRuleType }))
              }
            >
              {RULE_TYPES.map((type) => (
                <MenuItem key={type} value={type}>{getRuleTypeLabel(type, t)}</MenuItem>
              ))}
            </Select>
          </FormControl>

          {form.rule_type === "range" && (
            <Stack direction="row" spacing={1}>
              <TextField
                label={t("dataQuality.formLabelMin")}
                size="small"
                inputProps={{ inputMode: "decimal" }}
                value={form.range_min}
                onChange={(e) => setForm((f) => ({ ...f, range_min: e.target.value }))}
                sx={{ flex: 1 }}
              />
              <TextField
                label={t("dataQuality.formLabelMax")}
                size="small"
                inputProps={{ inputMode: "decimal" }}
                value={form.range_max}
                onChange={(e) => setForm((f) => ({ ...f, range_max: e.target.value }))}
                sx={{ flex: 1 }}
              />
            </Stack>
          )}

          {form.rule_type === "regex" && (
            <TextField
              label={t("dataQuality.formLabelRegexPattern")}
              size="small"
              value={form.regex_pattern}
              onChange={(e) => setForm((f) => ({ ...f, regex_pattern: e.target.value }))}
              fullWidth
              placeholder={t("dataQuality.formPlaceholderRegexPattern")}
            />
          )}

          {form.rule_type === "custom_sql" && (
            <TextField
              label={t("dataQuality.formLabelCustomSql")}
              size="small"
              multiline
              rows={3}
              value={form.custom_sql}
              onChange={(e) => setForm((f) => ({ ...f, custom_sql: e.target.value }))}
              fullWidth
              placeholder={isMeasure ? t("dataQuality.formPlaceholderMeasureSql") : t("dataQuality.formPlaceholderCustomSql")}
              helperText={
                <>
                  {isMeasure ? t("dataQuality.measureSqlHint") : t("dataQuality.rowSqlHint")}{" "}
                  {t("dataQuality.customSqlHint")}
                </>
              }
            />
          )}

          <FormControl size="small" fullWidth>
            <InputLabel>{t("dataQuality.formLabelSeverity")}</InputLabel>
            <Select inputProps={{ "aria-label": t("dataQuality.formLabelSeverity") }}
              value={form.severity}
              label={t("dataQuality.formLabelSeverity")}
              onChange={(e) =>
                setForm((f) => ({ ...f, severity: e.target.value as DataQualitySeverity }))
              }
            >
              {SEVERITIES.map((severity) => (
                <MenuItem key={severity} value={severity}>{getSeverityLabel(severity, t)}</MenuItem>
              ))}
            </Select>
          </FormControl>

          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={form.block_on_failure}
                onChange={(e) => setForm((f) => ({ ...f, block_on_failure: e.target.checked }))}
              />
            }
            label={
              <Typography variant="body2">
                {t("dataQuality.formLabelBlockOnFailure")}
              </Typography>
            }
          />
        </Stack>

        {createRule.isError && (
          <Alert severity="error" sx={{ mt: 1 }}>
            {extractApiError(createRule.error, t("dataQuality.createRuleError"))}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={createRule.isPending}>{t("common.cancel")}</Button>
        <Button
          variant="contained"
          onClick={() => createRule.mutate()}
          disabled={!form.name.trim() || createRule.isPending || !availability.ready ||
            fieldQuery.isError || !selectedField}
        >
          {createRule.isPending ? <CircularProgress size={18} /> : t("dataQuality.createButton")}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
