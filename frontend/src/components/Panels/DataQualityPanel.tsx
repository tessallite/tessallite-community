import { Fragment, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useDimensions, useMeasures, useModelPolicyAccess, useTargetAvailability } from "../../api/hooks";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ExpandLessIcon from "@mui/icons-material/ExpandLess";
import { dataQualityApi, modelTablesApi } from "../../api/client";
import { useConfirm } from "../Confirm";
import RuleCheckResult from "../ModelHealth/RuleCheckResult";
import DataQualityRuleDialog, { type DataQualityFieldList } from "./DataQualityRuleDialog";
import { getRuleTypeLabel, getSeverityLabel, getTargetTypeLabel } from "../../utils/dataQualityLabels";
import { extractApiError } from "../../utils/extractApiError";
import type {
  DataQualityRule,
  DataQualityTargetType,
  DataQualitySeverity,
  DataQualityViolation,
} from "../../api/types";

const SEVERITY_COLOR: Record<DataQualitySeverity, "default" | "warning" | "error"> = {
  info: "default",
  warn: "warning",
  error: "error",
};

export default function DataQualityPanel() {
  const { projectId, modelId } = useParams<{ projectId: string; modelId: string }>();
  if (!projectId || !modelId) return null;
  return <DataQualityRules key={`${projectId}/${modelId}`} projectId={projectId} modelId={modelId} />;
}

function DataQualityRules({ projectId, modelId }: { projectId: string; modelId: string }) {
  const qc = useQueryClient();
  const availability = useTargetAvailability(projectId, modelId);
  const authoringAllowed = useCanAuthorModel();
  const modelPolicyAccess = useModelPolicyAccess(projectId, modelId);
  const hasModelRole = modelPolicyAccess === true;
  const canAuthor = authoringAllowed && hasModelRole;
  const confirm = useConfirm();
  const t = useT();

  const { data: rules, isPending, isError, error } = useQuery<DataQualityRule[]>({
    queryKey: ["data-quality-rules", projectId, modelId],
    queryFn: () => dataQualityApi.list(projectId, modelId),
  });
  const dimensions = useDimensions(projectId, modelId);
  const measures = useMeasures(projectId, modelId);
  const tables = useQuery({
    queryKey: ["modelTablesWithAttributes", projectId, modelId],
    queryFn: () => modelTablesApi.listWithAttributes(projectId, modelId),
    enabled: hasModelRole,
  });
  const fields: Record<DataQualityTargetType, DataQualityFieldList> = {
    dimension: { ...dimensions, names: new Map(dimensions.data?.map(({ id, name }) => [id, name] as const)) },
    measure: { ...measures, names: new Map(measures.data?.map(({ id, name }) => [id, name] as const)) },
    column: {
      ...tables,
      isPending: modelPolicyAccess === undefined || (hasModelRole && tables.isPending),
      isError: hasModelRole && tables.isError,
      names: new Map((hasModelRole ? tables.data ?? [] : []).flatMap(({ table, attributes }) =>
        attributes.filter((attribute) => attribute.kind === "physical").map((attribute) => [
          attribute.id,
          `${table.alias || table.physical_name} · ${attribute.display_name || attribute.name}`,
        ] as const),
      )),
    },
  };

  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [expandedRuleId, setExpandedRuleId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const historyKey = ["data-quality-violations", projectId, modelId];
  const history = useQuery<DataQualityViolation[]>({
    queryKey: [...historyKey, expandedRuleId],
    queryFn: () => dataQualityApi.listViolations(projectId, modelId, expandedRuleId!),
    enabled: Boolean(expandedRuleId && !isError && rules?.some((rule) =>
      rule.id === expandedRuleId && (rule.last_violation_count ?? 0) > 0)),
  });

  function targetLabel(rule: DataQualityRule) {
    const catalogue = fields[rule.target_type];
    const name = catalogue?.names.get(rule.target_id);
    if (name != null) return name;
    if (catalogue?.isPending) return t("dataQuality.loadingFields");
    if (catalogue?.isError) return extractApiError(catalogue.error, t("dataQuality.loadFieldsError"));
    return t("dataQuality.fieldUnavailable");
  }

  function invalidate() {
    qc.invalidateQueries({ queryKey: ["data-quality-rules", projectId, modelId] });
    qc.invalidateQueries({ queryKey: ["alerts", projectId, modelId] });
  }

  const toggleRule = useMutation({
    mutationFn: (rule: DataQualityRule) => {
      availability.assertAvailable(rule.target_type, rule.target_id);
      return dataQualityApi.update(projectId, modelId, rule.id, { is_enabled: !rule.is_enabled });
    },
    onMutate: () => setActionError(null),
    onError: (err) => setActionError(extractApiError(err, t("dataQuality.updateRuleError"))),
    onSuccess: invalidate,
  });

  const deleteRule = useMutation({
    mutationFn: (ruleId: string) => {
      const rule = rules?.find((item) => item.id === ruleId);
      availability.assertAvailable(rule?.target_type ?? "column", rule?.target_id);
      return dataQualityApi.delete(projectId, modelId, ruleId);
    },
    onMutate: () => setActionError(null),
    onError: (err) => setActionError(extractApiError(err, t("dataQuality.deleteRuleError"))),
    onSuccess: (_data, ruleId) => {
      qc.removeQueries({ queryKey: [...historyKey, ruleId] });
      setExpandedRuleId((id) => id === ruleId ? null : id);
      invalidate();
    },
  });

  const clearViolations = useMutation({
    mutationFn: (ruleId: string) => {
      const rule = rules?.find((item) => item.id === ruleId);
      availability.assertAvailable(rule?.target_type ?? "column", rule?.target_id);
      return dataQualityApi.clearViolations(projectId, modelId, ruleId);
    },
    onMutate: () => setActionError(null),
    onError: (err) => setActionError(extractApiError(err, t("dataQuality.clearHistoryError"))),
    onSuccess: (_data, ruleId) => {
      qc.invalidateQueries({ queryKey: [...historyKey, ruleId] });
      invalidate();
    },
  });

  async function handleDelete(rule: DataQualityRule) {
    const contextKey = availability.contextKey;
    const confirmed = await confirm({
      title: t("dataQuality.deleteRuleTitle"),
      message: t("dataQuality.deleteRuleMessage", { name: rule.name }),
    });
    if (confirmed) {
      try {
        availability.assertCurrent(contextKey);
        deleteRule.mutate(rule.id);
      } catch (err) {
        setActionError(extractApiError(err, t("workingTarget.changed")));
      }
    }
  }

  return (
    <Box>
      <Stack direction="row" alignItems="center" mb={1.5} spacing={1}>
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {t("dataQuality.panelDescription")}
        </Typography>
        {canAuthor && <Button
          size="small"
          variant="outlined"
          startIcon={<AddIcon />}
          onClick={() => setCreateDialogOpen(true)}
        >
          {t("dataQuality.addRule")}
        </Button>}
      </Stack>

      {actionError && <Alert severity="error" sx={{ mb: 1 }}>{actionError}</Alert>}
      {isPending ? (
        <CircularProgress size={20} />
      ) : isError ? (
        <Alert severity="error">{extractApiError(error, t("dataQuality.loadRulesError"))}</Alert>
      ) : (rules ?? []).length === 0 ? (
        <Typography variant="body2" color="text.secondary">
          {t("dataQuality.noRulesDefined")}
        </Typography>
      ) : (
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>{t("dataQuality.tableHeaderName")}</TableCell>
              <TableCell>{t("dataQuality.formLabelField")}</TableCell>
              <TableCell>{t("dataQuality.tableHeaderRuleType")}</TableCell>
              <TableCell>{t("dataQuality.tableHeaderSeverity")}</TableCell>
              <TableCell>{t("dataQuality.tableHeaderBlock")}</TableCell>
              <TableCell>{t("dataQuality.tableHeaderLastCheck")}</TableCell>
              <TableCell>{t("dataQuality.tableHeaderViolations")}</TableCell>
              <TableCell />
            </TableRow>
          </TableHead>
          <TableBody>
            {(rules ?? []).map((rule) => (
              <Fragment key={rule.id}>
                <TableRow aria-disabled={!availability.allows(rule.target_type, rule.target_id)} title={availability.reason(rule.target_type, rule.target_id)}
                  sx={{ filter: availability.allows(rule.target_type, rule.target_id) ? undefined : "grayscale(1)", opacity: availability.allows(rule.target_type, rule.target_id) ? rule.is_enabled ? 1 : 0.5 : 0.4 }}>
                  <TableCell>{rule.name}</TableCell>
                  <TableCell>
                    {targetLabel(rule)}
                    <Typography component="div" variant="caption" color="text.secondary">
                      {getTargetTypeLabel(rule.target_type, t)}
                    </Typography>
                  </TableCell>
                  <TableCell>{getRuleTypeLabel(rule.rule_type, t)}</TableCell>
                  <TableCell>
                    <Chip
                      label={getSeverityLabel(rule.severity as DataQualitySeverity, t)}
                      size="small"
                      color={SEVERITY_COLOR[rule.severity as DataQualitySeverity] ?? "default"}
                    />
                  </TableCell>
                  <TableCell>
                    {rule.block_on_failure ? (
                      <Chip label={t("common.yes")} size="small" color="error" variant="outlined" />
                    ) : (
                      <Typography variant="caption" color="text.disabled">—</Typography>
                    )}
                  </TableCell>
                  <TableCell sx={{ whiteSpace: "nowrap" }}>
                    {rule.last_checked_at
                      ? formatDateTime(rule.last_checked_at)
                      : t("common.separator")}
                  </TableCell>
                  <TableCell>
                    <RuleCheckResult rule={rule} />
                    {rule.last_violation_count != null && rule.last_violation_count > 0 && (
                      <Tooltip title={t("dataQuality.viewViolationHistory")}>
                        <IconButton size="small" aria-label={t("dataQuality.viewViolationHistory")}
                          aria-expanded={expandedRuleId === rule.id}
                          onClick={() => setExpandedRuleId((id) => id === rule.id ? null : rule.id)}>
                          {expandedRuleId === rule.id ? (
                            <ExpandLessIcon fontSize="small" />
                          ) : (
                            <ExpandMoreIcon fontSize="small" />
                          )}
                        </IconButton>
                      </Tooltip>
                    )}
                  </TableCell>
                  <TableCell align="right">
                    {canAuthor && <>
                    <Tooltip title={rule.is_enabled ? t("dataQuality.disableRule") : t("dataQuality.enableRule")}>
                      <Button
                        size="small"
                        variant="text"
                        disabled={toggleRule.isPending || !availability.allows(rule.target_type, rule.target_id)}
                        onClick={() => toggleRule.mutate(rule)}
                      >
                        {rule.is_enabled ? t("dataQuality.disable") : t("dataQuality.enable")}
                      </Button>
                    </Tooltip>
                    {(rule.last_violation_count ?? 0) > 0 && (
                      <Tooltip title={t("dataQuality.clearViolationHistory")}>
                        <Button
                          size="small"
                          variant="text"
                          color="warning"
                          onClick={() => clearViolations.mutate(rule.id)}
                          disabled={clearViolations.isPending || !availability.allows(rule.target_type, rule.target_id)}
                        >
                          {t("dataQuality.clear")}
                        </Button>
                      </Tooltip>
                    )}
                    <Tooltip title={t("dataQuality.deleteRule")}>
                      <IconButton size="small" aria-label={t("dataQuality.deleteRule")}
                        disabled={deleteRule.isPending || !availability.allows(rule.target_type, rule.target_id)}
                        onClick={() => handleDelete(rule)}>
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                    </>}
                  </TableCell>
                </TableRow>
                {expandedRuleId === rule.id && (rule.last_violation_count ?? 0) > 0 && (
                  <TableRow>
                    <TableCell colSpan={8} sx={{ py: 0 }}>
                      <Box sx={{ px: 2, pb: 1, pt: 0.5 }}>
                        {history.isPending ? (
                          <CircularProgress size={16} />
                        ) : history.isError ? (
                          <Alert severity="error">{extractApiError(history.error, t("dataQuality.loadHistoryError"))}</Alert>
                        ) : !history.data?.length ? (
                          <Typography variant="caption" color="text.secondary">
                            {t("dataQuality.noViolationHistory")}
                          </Typography>
                        ) : (
                          <Table size="small">
                            <TableHead>
                              <TableRow>
                                <TableCell>{t("dataQuality.tableHeaderDetectedAt")}</TableCell>
                                <TableCell>{t("dataQuality.tableHeaderCount")}</TableCell>
                                <TableCell>{t("dataQuality.tableHeaderSampleValues")}</TableCell>
                              </TableRow>
                            </TableHead>
                            <TableBody>
                              {history.data.map((v) => (
                                <TableRow key={v.id}>
                                  <TableCell>{formatDateTime(v.detected_at)}</TableCell>
                                  <TableCell>{v.violation_count}</TableCell>
                                  <TableCell>
                                    {v.sample_values?.values
                                      ? (v.sample_values.values as string[]).join(", ")
                                      : t("common.separator")}
                                  </TableCell>
                                </TableRow>
                              ))}
                            </TableBody>
                          </Table>
                        )}
                      </Box>
                      <Divider />
                    </TableCell>
                  </TableRow>
                )}
              </Fragment>
            ))}
          </TableBody>
        </Table>
      )}

      {canAuthor && createDialogOpen && (
        <DataQualityRuleDialog
          projectId={projectId}
          modelId={modelId}
          fields={fields}
          availability={availability}
          onClose={() => setCreateDialogOpen(false)}
          onCreated={() => {
            invalidate();
            setCreateDialogOpen(false);
          }}
        />
      )}
    </Box>
  );
}
