/**
 * Impact Analysis panel (Bug-7787, Phase 4, spec section 11.2).
 *
 * A two-pane workbench for exploring model-side dependency impact:
 * - Left: object selector and dependent list grouped by severity.
 * - Right: selected impact detail with dependency path, effect, and field.
 * - Summary strip showing hard/soft/cascade counts.
 * - Inspect, delete, and validate a proposed change.
 */
import { useCallback, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  Divider,
  FormControl,
  InputLabel,
  List,
  ListItemButton,
  ListItemText,
  MenuItem,
  Paper,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useImpactCatalogue, useImpactQuery } from "../../api/hooks";
import { useT } from "../../i18n";
import { withoutMarks } from "../../i18n/bidi";
import { extractApiError } from "../../utils/extractApiError";
import type {
  ImpactCatalogueItem,
  ImpactChange,
  ImpactItem,
  ImpactOperation,
  ImpactQueryRequest,
} from "../../api/types_domains/model_impact";

// Severity styling: hard = error, soft = warning, info = info.
const SEVERITY_COLOR: Record<string, "error" | "warning" | "info" | "default"> = {
  hard_break: "error",
  soft_degrade: "warning",
  informational: "info",
};

const SEVERITY_LABEL: Record<string, string> = {
  hard_break: "impactAnalysis.severity.hardBreak",
  soft_degrade: "impactAnalysis.severity.softDegrade",
  informational: "impactAnalysis.severity.informational",
};

export default function ImpactAnalysisPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const t = useT();

  const [search, setSearch] = useState("");
  const [selectedObject, setSelectedObject] = useState<ImpactCatalogueItem | null>(null);
  const [operation, setOperation] = useState<ImpactOperation>("inspect");
  const [selectedImpactId, setSelectedImpactId] = useState<string | null>(null);

  const [cursors, setCursors] = useState<string[]>([]);
  const [changeKind, setChangeKind] = useState<ImpactChange["change_kind"]>("rename");
  const [changedField, setChangedField] = useState("");
  const [proposedValue, setProposedValue] = useState("");
  const [submittedChange, setSubmittedChange] = useState<ImpactChange | null>(null);

  const catalogue = useImpactCatalogue(projectId!, modelId!, {
    search: search || undefined,
    cursor: cursors[cursors.length - 1],
  });
  const supportedChanges: NonNullable<ImpactCatalogueItem["supported_changes"]> =
    selectedObject?.supported_changes ?? {};
  const availableFields = supportedChanges[changeKind] ?? [];
  const field = changedField || availableFields[0];

  const queryBody: ImpactQueryRequest | null = useMemo(() => {
    if (!selectedObject || (operation === "change" && !submittedChange)) return null;
    return {
      target: {
        object_type: selectedObject.object_type,
        object_id: selectedObject.object_id,
      },
      operation,
      ...(submittedChange && operation === "change" ? { change: submittedChange } : {}),
    };
  }, [selectedObject, operation, submittedChange]);

  const impact = useImpactQuery(projectId!, modelId!, queryBody);
  const report = impact.isError ? undefined : impact.data;
  const selectedImpact = report?.impacts.find((item) => item.impact_id === selectedImpactId) ?? null;
  const unresolvedObjects = [...new Set(report?.diagnostics
    .filter((item) => item.type?.startsWith("unresolved"))
    .map((item) => report.path_node_labels?.[item.owner])
    .filter((label): label is string => Boolean(label)) ?? [])];
  const incomplete = report && (
    report.summary.truncated || report.summary.unresolved > 0
    || report.cycles.length > 0 || report.diagnostics.length > 0
  );

  const handleObjectSelect = useCallback(
    (_: unknown, value: ImpactCatalogueItem | null) => {
      setSelectedObject(value);
      setSelectedImpactId(null);
      setSubmittedChange(null);
      setProposedValue("");
      setChangedField("");
      const kinds = Object.keys(value?.supported_changes ?? {}) as ImpactChange["change_kind"][];
      setChangeKind(kinds.includes("rename") ? "rename" : kinds[0] ?? "rename");
      if (!kinds.length) setOperation((previous) => previous === "change" ? "inspect" : previous);
    },
    [],
  );

  function runChangePreview() {
    if (!field) return;
    setSelectedImpactId(null);
    if (submittedChange) {
      void impact.refetch();
      return;
    }
    const value = proposedValue.trim();
    setSubmittedChange({
      change_kind: changeKind,
      changed_fields: [field],
      proposed_values: {
        [field]: changeKind === "classification"
          ? value.split(",").map((item) => item.trim()).filter(Boolean)
          : value || null,
      },
    });
  }

  // Group impacts by severity.
  const grouped = useMemo(() => {
    if (!report) return { hard: [], soft: [], info: [] };
    const hard: ImpactItem[] = [];
    const soft: ImpactItem[] = [];
    const info: ImpactItem[] = [];
    for (const item of report.impacts) {
      if (item.severity === "hard_break") hard.push(item);
      else if (item.severity === "soft_degrade") soft.push(item);
      else info.push(item);
    }
    return { hard, soft, info };
  }, [report]);

  return (
    <Box sx={{ p: 2 }}>
      <Typography variant="h6" gutterBottom>
        {t("impactAnalysis.title")}
      </Typography>

      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        {t("impactAnalysis.description")}
      </Typography>

      {/* Object selector + operation */}
      <Stack direction="row" spacing={2} sx={{ mb: 2 }} alignItems="flex-start">
        <Autocomplete
          sx={{ flex: 1 }}
          size="small"
          options={catalogue.data?.items ?? []}
          filterOptions={(options) => options}
          getOptionLabel={(opt) => withoutMarks(t("impactAnalysis.objectOption", {
            name: opt.display_name,
            type: t(`impactGuard.objectType.${opt.object_type}`, undefined, "common.other"),
          }))}
          groupBy={(opt) => t(`impactGuard.objectType.${opt.object_type}`, undefined, "common.other")}
          loading={catalogue.isLoading}
          value={selectedObject}
          onChange={handleObjectSelect}
          onInputChange={(_, value, reason) => {
            if (reason === "input" || reason === "clear") {
              setSearch(value);
              setCursors([]);
            }
          }}
          renderInput={(params) => (
            <TextField
              {...params}
              label={t("impactAnalysis.objectSearchLabel")}
              placeholder={t("impactAnalysis.objectSearchPlaceholder")}
            />
          )}
          isOptionEqualToValue={(opt, val) => opt.object_type === val.object_type && opt.object_id === val.object_id}
        />
        <FormControl size="small" sx={{ minWidth: 140 }}>
          <InputLabel>{t("impactAnalysis.operationLabel")}</InputLabel>
          <Select inputProps={{ "aria-label": t("impactAnalysis.operationLabel") }}
            value={operation}
            label={t("impactAnalysis.operationLabel")}
            onChange={(e) => {
              setOperation(e.target.value as ImpactOperation);
              setSelectedImpactId(null);
              setSubmittedChange(null);
            }}
          >
            <MenuItem value="inspect">{t("impactAnalysis.operationInspect")}</MenuItem>
            <MenuItem value="delete">{t("impactAnalysis.operationDelete")}</MenuItem>
            <MenuItem value="change" disabled={Object.keys(supportedChanges).length === 0}>
              {t("impactAnalysis.operationChange")}
            </MenuItem>
          </Select>
        </FormControl>
      </Stack>

      {catalogue.isError && (
        <Alert severity="error">{extractApiError(catalogue.error, t("impactAnalysis.catalogueUnavailable"))}</Alert>
      )}
      {(cursors.length > 0 || catalogue.data?.next_cursor) && (
        <Stack direction="row" spacing={1} sx={{ mb: 2 }}>
          <Button disabled={cursors.length === 0} onClick={() => setCursors(cursors.slice(0, -1))}>
            {t("impactAnalysis.previousObjects")}
          </Button>
          <Button
            disabled={!catalogue.data?.next_cursor}
            onClick={() => {
              const next = catalogue.data?.next_cursor;
              if (next) setCursors([...cursors, next]);
            }}
          >
            {t("impactAnalysis.nextObjects")}
          </Button>
        </Stack>
      )}

      {operation === "change" && field && (
        <Stack direction="row" spacing={1} sx={{ mb: 2 }} alignItems="center">
          <TextField
            select size="small" label={t("impactAnalysis.changeKind")} value={changeKind}
            onChange={(event) => {
              setChangeKind(event.target.value as ImpactChange["change_kind"]);
              setChangedField("");
              setProposedValue("");
              setSubmittedChange(null);
            }}
          >
            {Object.keys(supportedChanges).map((kind) => (
              <MenuItem key={kind} value={kind}>{t(`impactAnalysis.changeKind.${kind}`)}</MenuItem>
            ))}
          </TextField>
          {availableFields.length > 1 && (
            <TextField
              select size="small" label={t("impactAnalysis.changeField")} value={field}
              onChange={(event) => {
                setChangedField(event.target.value);
                setProposedValue("");
                setSubmittedChange(null);
              }}
            >
              {availableFields.map((name) => (
                <MenuItem key={name} value={name}>{t(`impactAnalysis.changeField.${name}`)}</MenuItem>
              ))}
            </TextField>
          )}
          <TextField
            size="small" sx={{ flex: 1 }} value={proposedValue}
            label={t(changeKind === "classification" ? "impactAnalysis.changeIds" : "impactAnalysis.changeValue")}
            onChange={(event) => {
              setProposedValue(event.target.value);
              setSubmittedChange(null);
            }}
          />
          <Button
            variant="outlined" onClick={runChangePreview}
            disabled={impact.isFetching || (changeKind === "rename" && !proposedValue.trim())}
          >
            {t("impactAnalysis.validateChange")}
          </Button>
        </Stack>
      )}

      {impact.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {extractApiError(impact.error, t("impactAnalysis.reportUnavailable"))}
        </Alert>
      )}
      {report && incomplete && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {t("impactAnalysis.incomplete")}
          {report.summary.truncated && <div>{t("impactAnalysis.truncated")}</div>}
          {report.cycles.length > 0 && <div>{t("impactAnalysis.cycles")}</div>}
          {(report.summary.unresolved > 0 || report.diagnostics.some((item) => item.type?.startsWith("unresolved"))) &&
            <div>{t("impactAnalysis.unresolved")}</div>}
          {unresolvedObjects.length > 0 && (
            <Box component="ul" sx={{ my: 0, pl: 2 }}>
              {unresolvedObjects.map((label) => <li key={label}>{label}</li>)}
            </Box>
          )}
        </Alert>
      )}

      {/* Summary strip */}
      {report && (
        <Stack direction="row" spacing={2} sx={{ mb: 2 }}>
          <Chip
            label={`${t("impactAnalysis.summary.hardBreaks")}: ${report.summary.hard_break}`}
            color={report.summary.hard_break > 0 ? "error" : "default"}
            variant={report.summary.hard_break > 0 ? "filled" : "outlined"}
            size="small"
          />
          <Chip
            label={`${t("impactAnalysis.summary.softChanges")}: ${report.summary.soft_degrade}`}
            color={report.summary.soft_degrade > 0 ? "warning" : "default"}
            variant={report.summary.soft_degrade > 0 ? "filled" : "outlined"}
            size="small"
          />
          <Chip
            label={`${t("impactAnalysis.summary.cascadeDeleted")}: ${report.summary.cascade_deleted}`}
            color="default"
            variant="outlined"
            size="small"
          />
          <Chip
            label={`${t("impactAnalysis.summary.total")}: ${report.summary.total}`}
            color="default"
            variant="outlined"
            size="small"
          />
        </Stack>
      )}

      {/* Guard decision alert */}
      {report && report.guard.decision === "blocked" && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("impactAnalysis.guard.blocked")}
        </Alert>
      )}
      {report && report.guard.decision === "blocked_unresolved" && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {t("impactAnalysis.guard.blockedUnresolved")}
        </Alert>
      )}
      {report && report.guard.decision === "acknowledgement_required" && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {t("impactAnalysis.guard.acknowledgementRequired")}
        </Alert>
      )}
      {report && report.guard.decision === "allowed" && report.summary.total === 0 && !incomplete && (
        <Alert severity="success" sx={{ mb: 2 }}>
          {t(operation === "change" ? "impactAnalysis.noChangeImpact" : "impactAnalysis.guard.noDependents")}
        </Alert>
      )}

      {/* Loading state */}
      {impact.isLoading && selectedObject && (
        <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
          <CircularProgress size={28} />
        </Box>
      )}

      {/* No object selected state */}
      {!selectedObject && (
        <Typography color="text.secondary" sx={{ py: 4, textAlign: "center" }}>
          {t("impactAnalysis.selectObjectPrompt")}
        </Typography>
      )}

      {/* Two-pane layout */}
      {report && report.summary.total > 0 && (
        <Stack direction="row" spacing={2} sx={{ minHeight: 300 }}>
          {/* Left pane: dependent list */}
          <Paper variant="outlined" sx={{ flex: 1, overflow: "auto", maxHeight: 500 }}>
            {grouped.hard.length > 0 && (
              <>
                <Typography
                  variant="subtitle2"
                  sx={{ px: 1.5, pt: 1, color: "error.main" }}
                >
                  {t("impactAnalysis.group.hardBreaks", { count: String(grouped.hard.length) })}
                </Typography>
                <ImpactList
                  items={grouped.hard}
                  selected={selectedImpact}
                  onSelect={(item) => setSelectedImpactId(item.impact_id)}
                  t={t}
                />
              </>
            )}
            {grouped.soft.length > 0 && (
              <>
                <Divider />
                <Typography
                  variant="subtitle2"
                  sx={{ px: 1.5, pt: 1, color: "warning.main" }}
                >
                  {t("impactAnalysis.group.softChanges", { count: String(grouped.soft.length) })}
                </Typography>
                <ImpactList
                  items={grouped.soft}
                  selected={selectedImpact}
                  onSelect={(item) => setSelectedImpactId(item.impact_id)}
                  t={t}
                />
              </>
            )}
            {grouped.info.length > 0 && (
              <>
                <Divider />
                <Typography
                  variant="subtitle2"
                  sx={{ px: 1.5, pt: 1, color: "info.main" }}
                >
                  {t("impactAnalysis.group.informational", { count: String(grouped.info.length) })}
                </Typography>
                <ImpactList
                  items={grouped.info}
                  selected={selectedImpact}
                  onSelect={(item) => setSelectedImpactId(item.impact_id)}
                  t={t}
                />
              </>
            )}
          </Paper>

          {/* Right pane: selected impact detail */}
          <Paper variant="outlined" sx={{ flex: 1, p: 2, overflow: "auto", maxHeight: 500 }}>
            {selectedImpact ? (
              <ImpactDetail item={selectedImpact} t={t} labels={report.path_node_labels ?? {}} />
            ) : (
              <Typography color="text.secondary" sx={{ py: 4, textAlign: "center" }}>
                {t("impactAnalysis.selectImpactPrompt")}
              </Typography>
            )}
          </Paper>
        </Stack>
      )}
    </Box>
  );
}

// --- Sub-components ---

function ImpactList({
  items,
  selected,
  onSelect,
  t,
}: {
  items: ImpactItem[];
  selected: ImpactItem | null;
  onSelect: (item: ImpactItem) => void;
  t: ReturnType<typeof useT>;
}) {
  return (
    <List dense disablePadding>
      {items.map((item) => (
        <ListItemButton
          key={item.impact_id}
          selected={selected?.impact_id === item.impact_id}
          onClick={() => onSelect(item)}
          sx={{ py: 0.5 }}
        >
          <ListItemText
            primary={item.object.display_name}
            secondary={t(`impactGuard.objectType.${item.object.object_type}`, undefined, "common.other")}
            primaryTypographyProps={{ variant: "body2" }}
            secondaryTypographyProps={{ variant: "caption" }}
          />
          <Chip
            label={t(SEVERITY_LABEL[item.severity] ?? "common.other")}
            color={SEVERITY_COLOR[item.severity] ?? "default"}
            size="small"
            variant="outlined"
            sx={{ ml: 1 }}
          />
        </ListItemButton>
      ))}
    </List>
  );
}

function ImpactDetail({
  item,
  t,
  labels,
}: {
  item: ImpactItem;
  labels: Record<string, string>;
  t: ReturnType<typeof useT>;
}) {
  return (
    <Stack spacing={1.5}>
      <Typography variant="subtitle1">{item.object.display_name}</Typography>
      <Stack direction="row" spacing={1}>
        <Chip
          label={t(SEVERITY_LABEL[item.severity] ?? "common.other")}
          color={SEVERITY_COLOR[item.severity] ?? "default"}
          size="small"
        />
        <Chip
          label={t(`impactGuard.objectType.${item.object.object_type}`, undefined, "common.other")}
          size="small"
          variant="outlined"
        />
      </Stack>

      <Box>
        <Typography variant="caption" color="text.secondary">
          {t("impactAnalysis.detail.effect")}
        </Typography>
        <Typography variant="body2">
          {t(`impactAnalysis.effect.${item.effect}`, undefined, "impactAnalysis.effect.unknown")}
        </Typography>
      </Box>

      <Box>
        <Typography variant="caption" color="text.secondary">
          {t("impactAnalysis.detail.deletePolicy")}
        </Typography>
        <Typography variant="body2">
          {t(`impactAnalysis.deletePolicy.${item.delete_policy}`, undefined, "impactAnalysis.deletePolicy.unknown")}
        </Typography>
      </Box>

      <Box>
        <Typography variant="caption" color="text.secondary">
          {t("impactAnalysis.detail.depth")}
        </Typography>
        <Typography variant="body2">{item.min_depth}</Typography>
      </Box>

      {item.direct && (
        <Chip label={t("impactAnalysis.detail.direct")} size="small" color="primary" variant="outlined" />
      )}

      {/* Dependency path */}
      {item.paths.length > 0 && (
        <Box>
          <Typography variant="caption" color="text.secondary">
            {t("impactAnalysis.detail.dependencyPath")}
          </Typography>
          {item.paths.map((path, idx) => (
            <Typography key={idx} variant="body2" sx={{ fontFamily: "monospace", fontSize: 11 }}>
              {path.nodes.map((token) => labels[token] ?? t("impactAnalysis.unknownPathObject")).join(" → ")}
            </Typography>
          ))}
        </Box>
      )}

      {/* Reason */}
      {item.reason_key && (
        <Box>
          <Typography variant="caption" color="text.secondary">
            {t("impactAnalysis.detail.reason")}
          </Typography>
          <Typography variant="body2">{t(item.reason_key, item.reason_params) === item.reason_key
            ? t("impactAnalysis.reason.generic") : t(item.reason_key, item.reason_params)}</Typography>
        </Box>
      )}
    </Stack>
  );
}
