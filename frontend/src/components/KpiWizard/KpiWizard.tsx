/**
 * KpiWizard — Main orchestrator for the KPI v2 wizard dialog.
 *
 * Manages step navigation, form state, expression generation,
 * live validation, and save/update logic.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Step,
  StepButton,
  Stepper,
} from "@mui/material";
import { useT } from "../../i18n";
import { kpisApi } from "../../api/client";
import { extractApiError } from "../../utils/extractApiError";
import { recordCreate, recordUpdate } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import { useBuilderStore } from "../../store/builderStore";
import type {
  Dimension,
  FieldSurfaceScope,
  Kpi,
  KpiAdhocRequest,
  KpiCreate,
  KpiValidationResponse,
  Measure,
} from "../../api/types";
import type { KpiWizardFormState, WizardStep } from "./types";
import { EMPTY_FORM } from "./types";
import { isChildScoredComposite, buildExpression, buildTargetExpression, extractMeasureReferences, growthRateInputs, measureInputs, movingWindowInputs, movingWindowSize, rewriteMeasureReferences } from "./expressionBuilder";
import CodeIcon from "@mui/icons-material/Code";
import AutoFixHighIcon from "@mui/icons-material/AutoFixHigh";
import KpiWizardStep1TypeInputs from "./KpiWizardStep1TypeInputs";
import KpiWizardStep2TargetDirection from "./KpiWizardStep2TargetDirection";
import KpiWizardStep3Thresholds from "./KpiWizardStep3Thresholds";
import { presentationMetaForDirection } from "../KpiBusinessBuilder/KpiThresholdEditor";
import { savedGuidedMeasureTarget } from "../KpiBusinessBuilder/businessDefinition";
import { optionalKpiField } from "../../utils/kpiPayload";
import KpiWizardStep4Display from "./KpiWizardStep4Display";
import KpiWizardStep5Review from "./KpiWizardStep5Review";
import KpiLifecycle from "./KpiLifecycle";
import KpiPreviewCard from "./KpiPreviewCard";
import { KpiFormulaEditor } from "./FormulaEditor";

/** Template data used to pre-fill the wizard in create mode. */
export interface KpiTemplateInit {
  name: string;
  display_name: string;
  description: string;
  display_folder: string;
  expression: string;
  kpi_type: string;
  direction: string;
  status_graphic: string;
  trend_graphic: string;
}

interface Props {
  open: boolean;
  onClose: () => void;
  onSaved: () => void;
  projectId: string;
  modelId: string;
  measures: Measure[];
  dimensions: Dimension[];
  kpis: Kpi[];
  /** Pre-filled form for editing. Null = create mode. */
  editKpi: Kpi | null;
  /** Template data to pre-fill in create mode. Cleared after first open. */
  initialTemplate?: KpiTemplateInit | null;
  canEdit: boolean;
  scope?: FieldSurfaceScope;
  scopeReady?: boolean;
  measureReasons?: Record<string, string>;
  dimensionReasons?: Record<string, string>;
  kpiReasons?: Record<string, string>;
}

const STEP_LABELS = [
  "kpis.wizard.v2.stepType",
  "kpis.wizard.v2.stepTarget",
  "kpis.wizard.v2.stepThresholds",
  "kpis.wizard.v2.stepDisplay",
  "kpis.wizard.v2.stepReview",
] as const;

function withExpressionInputs(form: KpiWizardFormState, measures: Measure[]): KpiWizardFormState {
  if (!form.expression) return form;

  const window = form.kpi_type === "moving_window" ? movingWindowInputs(form.expression) : null;
  const timed = window ?? (form.kpi_type === "growth_rate" ? growthRateInputs(form.expression) : null);
  const [primaryName, secondaryName] = timed
    ? [timed.measureName]
    : measureInputs(form.kpi_type, form.expression) ?? [];

  return {
    ...form,
    primaryMeasure: measures.find(m => m.name === primaryName)?.id ?? "",
    secondaryMeasure: measures.find(m => m.name === secondaryName)?.id ?? "",
    calculation_grain: timed?.grain ?? form.calculation_grain,
    window_size: window?.windowSize ?? movingWindowSize(form.expression) ?? form.window_size,
  };
}

function kpiToFormState(kpi: Kpi, nullDefault: string, t: (key: string) => string): KpiWizardFormState {
  const guidedMeasure = savedGuidedMeasureTarget(kpi);
  return {
    name: kpi.name,
    display_name: kpi.display_name ?? "",
    description: kpi.description ?? "",
    display_folder: kpi.display_folder ?? "",
    kpi_type: kpi.kpi_type ?? "",
    expression: kpi.expression ?? "",
    calc_agg_mode: kpi.calc_agg_mode ?? "automatic",
    inner_agg: kpi.inner_agg ?? "",
    inner_grain: kpi.inner_grain ?? "",
    outer_agg: kpi.outer_agg ?? "",
    target_type: kpi.target_type ?? "",
    target_value: kpi.target_value != null ? String(kpi.target_value) : "",
    target_measure_id: guidedMeasure?.measure_id ?? kpi.target_measure_id ?? "",
    target_expression: (guidedMeasure ? guidedMeasure.expression : kpi.target_expression) ?? "",
    target_period: kpi.target_period ?? "",
    direction: kpi.direction ?? "higher_is_better",
    presentation_type: kpi.presentation_type ?? "",
    presentation_meta: presentationMetaForDirection(kpi.presentation_meta ?? null, kpi.direction ?? "higher_is_better"),
    trend_period: kpi.trend_period ?? "month",
    trend_threshold: kpi.trend_threshold != null ? String(kpi.trend_threshold) : "0.01",
    trend_sparkline_periods: kpi.trend_sparkline_periods != null ? String(kpi.trend_sparkline_periods) : "12",
    window_size: EMPTY_FORM.window_size,
    calculation_grain: EMPTY_FORM.calculation_grain,
    format_token: kpi.format_token ?? "",
    format_custom: kpi.format_custom ?? "",
    unit_label: kpi.unit_label ?? "",
    null_display_value: kpi.null_display_value ?? nullDefault,
    weight: kpi.weight != null ? String(kpi.weight) : "",
    parent_kpi_id: kpi.parent_kpi_id ?? "",
    indicator_type: kpi.indicator_type ?? "none",
    time_dimension_id: kpi.time_dimension_id ?? "",
    snapshot_frequency: kpi.snapshot_frequency ?? "",
    snapshot_retention: kpi.snapshot_retention != null ? String(kpi.snapshot_retention) : "90",
    certification_status: kpi.certification_status ?? "draft",
    owner_user_id: kpi.owner_user_id ?? "",
    primaryMeasure: "",
    secondaryMeasure: "",
    status_graphic: kpi.status_graphic ?? t("kpis.wizard.v2.statusTrafficLight"),
    trend_graphic: kpi.trend_graphic ?? t("kpis.wizard.v2.statusStandardArrow"),
  };
}

/** Derive a technical name (slug) from a free-text display name. */
function slugify(s: string): string {
  return (
    s
      .toLowerCase()
      .trim()
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "") || "kpi"
  );
}

export default function KpiWizard({
  open,
  onClose,
  onSaved,
  projectId,
  modelId,
  measures,
  dimensions,
  kpis,
  editKpi,
  initialTemplate,
  canEdit,
  scope,
  scopeReady = true,
  measureReasons = {},
  dimensionReasons = {},
  kpiReasons = {},
}: Props) {
  const t = useT();
  const tRef = useRef(t);
  tRef.current = t;

  const editMode = editKpi !== null;

  const [step, setStep] = useState<WizardStep>(0);
  const [draft, setDraft] = useState<KpiWizardFormState & { expressionCleared?: boolean; fromFormulaTemplate?: boolean }>(EMPTY_FORM);
  // Direct edits retire the template. Switching editors keeps its selections.
  const [template, setTemplate] = useState<{
    origin: "gallery" | "formula";
    expression: string;
    mapping: Record<string, string>;
    labels?: Record<string, string>;
  }>();
  const templateExpression = template?.expression;
  const formulaTemplate = template?.origin === "formula";

  // The mapping owns identity. Only convert IDs to DSL names against this
  // render's measures, before inferring inputs or constructing any request.
  const unmapped: string[] = [];
  const unavailable: string[] = [];
  const selectedIds: Record<string, string> = {};
  const replacements: Record<string, string> = {};
  const defaults: Record<string, string> = {};
  for (const name of extractMeasureReferences(templateExpression ?? "")) {
    const id = template?.mapping[name];
    const measure = !formulaTemplate && id === undefined
      ? measures.find(m => m.name === name && !measureReasons[m.id])
      : measures.find(m => m.id === id);
    selectedIds[name] = measure?.id ?? "";
    if (measure?.name && !measureReasons[measure.id]) {
      replacements[name] = measure.name;
      if (id === undefined) defaults[name] = measure.id;
    } else if (id) {
      unavailable.push(measure?.name || template?.labels?.[name] || name);
    } else {
      unmapped.push(name);
    }
  }
  // Pin exact-name defaults when first available, including late query results.
  // A subsequent reuse of that name must not silently change the selection.
  if (template && Object.keys(defaults).length) {
    setTemplate({ ...template, mapping: { ...template.mapping, ...defaults } });
  }
  const mappedExpression = templateExpression === undefined
    ? undefined : rewriteMeasureReferences(templateExpression, replacements);

  const form = useMemo(() => {
    const inputs = withExpressionInputs(
      mappedExpression === undefined ? draft : { ...draft, expression: mappedExpression }, measures,
    );
    if (inputs.calc_agg_mode === "aggregate_of_aggregate") return inputs;

    // These controls are hidden in other modes. Preserve stored settings
    // for those modes, including a row-first or pre-aggregated outer reducer.
    const stored = editKpi?.calc_agg_mode === "aggregate_of_aggregate" ? null : editKpi;
    return {
      ...inputs,
      inner_agg: stored?.inner_agg ?? "",
      inner_grain: stored?.inner_grain ?? "",
      outer_agg: stored?.outer_agg ?? "",
    };
  }, [draft, editKpi, mappedExpression, measures]);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [editorMode, setEditorMode] = useState<"wizard" | "formula">("wizard");

  const scoped = !!(scope?.personaId || scope?.factGroupId || Object.keys(scope?.modelPersonas ?? {}).length || Object.keys(scope?.modelFactGroups ?? {}).length);
  // Generated expressions
  const generatedExpression = useMemo(
    () => draft.expressionCleared ? "" : form.expression || buildExpression(form, measures),
    [draft.expressionCleared, form, measures],
  );

  const generatedTargetExpression = useMemo(
    () => form.target_expression && (form.target_type === "expression" || form.target_type === "measure")
      ? form.target_expression
      : buildTargetExpression(form, measures),
    [form, measures],
  );

  if (!template && (initialTemplate || draft.fromFormulaTemplate)) {
    const availableMeasureNames = new Set(measures.filter(m => !measureReasons[m.id]).map(m => m.name));
    for (const refName of extractMeasureReferences(generatedExpression)) {
      if (!availableMeasureNames.has(refName)) {
        unavailable.push(refName);
      }
    }
  }
  const fieldReason = [
    ...(templateExpression ? [] : [measureReasons[form.primaryMeasure], measureReasons[form.secondaryMeasure]]),
    measureReasons[form.target_measure_id],
    dimensionReasons[form.time_dimension_id],
    kpiReasons[form.parent_kpi_id],
  ].find(Boolean);
  const templateReason = unavailable.length
    ? t(formulaTemplate ? "kpis.formula.unavailable" : "templateGallery.unavailable", { names: unavailable.join(", ") })
    : unmapped.length ? t("kpis.wizard.v2.mapMeasuresRequired", { names: unmapped.join(", ") }) : null;
  const expressionReady = scopeReady && !fieldReason && !templateReason;
  const selectionKey = JSON.stringify(template?.mapping);
  const actionInputs = JSON.stringify([
    projectId, modelId, editKpi?.id, scope, form, open, template, selectedIds,
    generatedExpression, generatedTargetExpression, expressionReady,
  ]);
  // Losing and regaining eligibility must not revive an earlier request.
  const actionKey = useMemo(() => ({ actionInputs }), [actionInputs]);
  const currentAction = useRef({key: actionKey, ready: expressionReady, canEdit, open});
  currentAction.current = {key: actionKey, ready: expressionReady, canEdit, open};
  function assertAction(key: typeof actionKey) {
    const current = currentAction.current;
    if (current.key !== key || !current.ready || !current.canEdit || !current.open)
      throw new Error(t("workingTarget.changed"));
  }
  useEffect(() => { setValidation(null); setValidationLoading(false); setSaving(false); }, [JSON.stringify(scope), scopeReady]);

  // Validation
  const [validation, setValidation] = useState<KpiValidationResponse | null>(null);
  const [validationLoading, setValidationLoading] = useState(false);

  // Reset form when dialog opens or editKpi changes
  useEffect(() => {
    if (open) {
      setTemplate(undefined);
      setStep(0);
      setEditorMode("wizard");
      setError(null);
      setValidation(null);
      if (editKpi) {
        setDraft(kpiToFormState(editKpi, t("kpis.wizard.v2.nullDisplayDefault"), t));
      } else if (initialTemplate) {
        setDraft({
          ...EMPTY_FORM,
          name: initialTemplate.name,
          display_name: initialTemplate.display_name,
          description: initialTemplate.description,
          display_folder: initialTemplate.display_folder,
          kpi_type: initialTemplate.kpi_type as KpiWizardFormState["kpi_type"],
          direction: (initialTemplate.direction as KpiWizardFormState["direction"]) || "higher_is_better",
          status_graphic: initialTemplate.status_graphic,
          trend_graphic: initialTemplate.trend_graphic,
        });
        setTemplate({ origin: "gallery", expression: initialTemplate.expression, mapping: {} });
      } else {
        setDraft({ ...EMPTY_FORM, null_display_value: t("kpis.wizard.v2.nullDisplayDefault") });
      }
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, editKpi, initialTemplate]);

  const handleChange = useCallback((patch: Partial<KpiWizardFormState>) => {
    const changesInputs = patch.primaryMeasure !== undefined || patch.secondaryMeasure !== undefined ||
      patch.window_size !== undefined || patch.calculation_grain !== undefined;
    const changesType = patch.kpi_type !== undefined && patch.kpi_type !== form.kpi_type;
    const rebuild = changesInputs || (changesType && form.primaryMeasure && template?.origin !== "gallery");
    if (patch.expression !== undefined || (formulaTemplate && rebuild)) setTemplate(undefined);
    setDraft(prev => {
      const inputs = formulaTemplate && rebuild ? form : withExpressionInputs(prev, measures);
      const next = { ...prev, ...inputs, ...patch };
      if (patch.direction !== undefined && patch.direction !== prev.direction) {
        next.presentation_meta = presentationMetaForDirection(next.presentation_meta, next.direction);
      }
      if (patch.target_type !== undefined || patch.target_measure_id !== undefined) {
        next.target_expression = patch.target_expression ?? "";
      }

      if (patch.expression !== undefined) {
        next.expressionCleared = patch.expression === "";
      } else if (rebuild) {
        next.expression = "";
        next.expressionCleared = false;
      }
      return next;
    });
  }, [measures, form, formulaTemplate, template]);

  const priorGuidedTarget = editKpi && savedGuidedMeasureTarget(editKpi);
  const retainsMeasureTarget = form.target_type === "measure" && !!priorGuidedTarget
    && form.target_measure_id === priorGuidedTarget.measure_id;
  const editsAuthoredPriorPeriod = form.target_type === "prior_period" &&
    editKpi?.target_type === "prior_period" && !!form.target_expression &&
    form.target_period !== (editKpi.target_period ?? "");
  let targetExpression: string | null = null;
  if (form.target_type === "prior_period" ||
      (editKpi?.business_definition && form.target_type === "measure" && form.target_measure_id)) {
    targetExpression = form.target_expression || null;
  } else if (form.target_type === "measure" || form.target_type === "expression") {
    targetExpression = generatedTargetExpression || null;
  }
  const calculationDate = form.time_dimension_id || null;
  // An edit sends the date only when it changed, so an emptied field clears it.
  const dateChanged = editKpi
    ? calculationDate !== (editKpi.time_dimension_id ?? null)
    : calculationDate !== null;
  const definitionPatch = {
    ...(!editKpi?.business_definition || generatedExpression !== editKpi.expression
      ? { expression: generatedExpression || undefined } : {}),
    ...(dateChanged ? { time_dimension_id: calculationDate } : {}),
    target_type: form.target_type || null,
    target_value: form.target_type === "static" ? form.target_value || null : null,
    target_measure_id: form.target_type === "measure" ? form.target_measure_id || null : null,
    ...(editsAuthoredPriorPeriod || (retainsMeasureTarget && !targetExpression)
      ? {} : { target_expression: targetExpression }),
    target_period: form.target_type === "prior_period" ? form.target_period || null : null,
  };
  const previewEdit: KpiAdhocRequest["edit"] = editKpi && (
    editKpi.business_definition || editsAuthoredPriorPeriod || form.presentation_meta?.evaluation_type === "z_score"
  )
    ? { kpi_id: editKpi.id, changes: definitionPatch }
    : undefined;

  // Validate expression when reaching review step
  useEffect(() => {
    if (!generatedExpression || !expressionReady) {
      setValidation(null);
      setValidationLoading(false);
      return;
    }
    if (step !== 4 || !projectId || !modelId) return;
    const key = actionKey;
    setValidationLoading(true);
    kpisApi
      .validateExpression(projectId, modelId, {
        expression: generatedExpression,
        target_expression: generatedTargetExpression || undefined,
        direction: form.direction,
      })
      .then(value => { if (currentAction.current.key === key) setValidation(value); })
      .catch(() => {
        if (currentAction.current.key !== key) return;
        setValidation({
          valid: false,
          errors: [{ code: "NETWORK_ERROR", message: tRef.current("kpis.wizard.v2.validationNetworkError"), position: null, suggestion: null }],
          warnings: [],
          referenced_measures: [],
          referenced_kpis: [],
          referenced_dimensions: [],
          has_time_intelligence: false,
          requires_time_dimension: false,
          detected_agg_mode: null,
          expression_tree: null,
          compiled_sql_preview: null,
        });
      })
      .finally(() => { if (currentAction.current.key === key) setValidationLoading(false); });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, generatedExpression, generatedTargetExpression, form.direction, projectId, modelId, actionKey, expressionReady]);

  // Step gating
  const hasType = Boolean(form.kpi_type);
  const hasExpression = Boolean(generatedExpression);
  const hasName = Boolean(form.display_name.trim() || form.name.trim());

  function canEnterStep(target: number): boolean {
    if (target === 0) return true;
    if (target >= 1 && !hasType) return false;
    if (target >= 4 && !hasName) return false;
    return true;
  }

  // Save
  async function handleSave() {
    const key = actionKey;
    const visit = captureHistoryVisit();
    setSaving(true);
    setError(null);

    const finalName = editMode
      ? form.name
      : form.name.trim() || slugify(form.display_name);

    const optional = <T,>(key: keyof Kpi, value: T | "" | null | undefined) =>
      optionalKpiField(value, editKpi, key);
    const payload: Record<string, unknown> = {
      name: finalName,
      display_name: optional("display_name", form.display_name),
      description: optional("description", form.description),
      display_folder: optional("display_folder", form.display_folder),
      kpi_type: optional("kpi_type", form.kpi_type),
      ...definitionPatch,
      calc_agg_mode: form.calc_agg_mode,
      inner_agg: optional("inner_agg", form.inner_agg),
      inner_grain: optional("inner_grain", form.inner_grain),
      outer_agg: optional("outer_agg", form.outer_agg),
      direction: form.direction,
      presentation_type: optional("presentation_type", form.presentation_type),
      presentation_meta: optional("presentation_meta", form.presentation_meta),
      trend_period: form.trend_period || undefined,
      trend_threshold: form.trend_threshold ? Number(form.trend_threshold) : undefined,
      trend_sparkline_periods: form.trend_sparkline_periods ? Number(form.trend_sparkline_periods) : undefined,
      format_token: optional("format_token", form.format_token),
      format_custom: optional("format_custom", form.format_token === "custom" ? form.format_custom : ""),
      unit_label: optional("unit_label", form.unit_label),
      // Required by the server: an emptied value is saved as blank text.
      null_display_value: editMode ? form.null_display_value : form.null_display_value || undefined,
      weight: optional("weight", form.weight ? Number(form.weight) : ""),
      parent_kpi_id: optional("parent_kpi_id", form.parent_kpi_id),
      indicator_type: form.indicator_type,
      snapshot_frequency: optional("snapshot_frequency", form.snapshot_frequency),
      snapshot_retention: form.snapshot_frequency && form.snapshot_retention ? Number(form.snapshot_retention) : undefined,
      status_graphic: form.status_graphic,
      trend_graphic: form.trend_graphic,
    };

    try {
      assertAction(key);
      // A composite without an expression has nothing to preview; the server
      // scores it from its children under the same scope.
      if (scoped && hasExpression) {
        await kpisApi.evaluateAdhoc(projectId, modelId, {
          ...(previewEdit ? { edit: previewEdit } : {
            expression: generatedExpression, target_expression: generatedTargetExpression || undefined,
          }),
          calc_agg_mode: form.calc_agg_mode, direction: form.direction,
          inner_agg: form.inner_agg || null,
          inner_grain: form.inner_grain || null,
          outer_agg: form.outer_agg || null,
          presentation_meta: form.presentation_meta ?? undefined,
          time_dimension: previewEdit ? undefined : form.time_dimension_id || undefined,
          trend_period: form.trend_period || undefined,
        }, scope);
        assertAction(key);
      }
      if (editMode && editKpi) {
        if (form.certification_status) {
          payload.certification_status = form.certification_status;
        }
        const saved = await kpisApi.update(projectId, modelId, editKpi.id, payload, "capture");
        if (saved.canvas_history) {
          recordUpdate(visit, "kpi", editKpi.id, saved.canvas_history.before, saved.canvas_history.after);
        } else if (saved.content_changed !== false) {
          // An unchanged save wrote nothing, so it has no undo step to miss.
          useBuilderStore.getState().setGlobalMessage(t("kpis.undoUnavailable"), "warning");
        }
      } else {
        const created = await kpisApi.create(projectId, modelId, payload as unknown as KpiCreate);
        recordCreate(visit, "kpi", created.id, payload);
      }
      onSaved();
      if (currentAction.current.key === key) onClose();
    } catch (err: unknown) {
      // Bug-8937/R2-B01: route through the canonical extractor instead of
      // JSON.stringify-ing the raw {error_code,field,ids,message} dict — the
      // server's actual reason (e.g. which id/field was wrong) now surfaces
      // instead of a raw JSON blob.
      setError(extractApiError(err, t("kpis.saveFailed")));
    } finally {
      setSaving(false);
    }
  }

  // Time-intelligence expressions evaluate via period-bounded queries and
  // cannot run without a time dimension — block save until one is picked.
  const needsTimeDimension =
    Boolean(validation?.requires_time_dimension || validation?.has_time_intelligence) &&
    !form.time_dimension_id;
  // A composite takes its value from its child KPIs and may have no expression.
  const editsComposite = editKpi?.kpi_type === "composite";
  const hasValue = hasExpression || (editsComposite && isChildScoredComposite(form.kpi_type, generatedExpression));
  const canSubmit = canEdit && expressionReady && hasName && hasValue && !needsTimeDimension;

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ pb: 1, display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        {editMode ? t("kpis.editTitle") : t("kpis.addTitle")}
        <Button
          size="small"
          variant="text"
          startIcon={editorMode === "wizard" ? <CodeIcon /> : <AutoFixHighIcon />}
          onClick={() => setEditorMode((m) => (m === "wizard" ? "formula" : "wizard"))}
        >
          {editorMode === "wizard" ? t("kpis.formula.switchToEditor") : t("kpis.formula.switchToWizard")}
        </Button>
      </DialogTitle>

      {editorMode === "wizard" && (
        <Box sx={{ px: 3, pt: 1 }}>
          <Stepper activeStep={step} alternativeLabel nonLinear>
            {STEP_LABELS.map((labelKey, i) => (
              <Step key={labelKey}>
                <StepButton
                  color="inherit"
                  onClick={() => setStep(i as WizardStep)}
                  disabled={!canEnterStep(i)}
                >
                  {t(labelKey)}
                </StepButton>
              </Step>
            ))}
          </Stepper>
        </Box>
      )}

      <DialogContent dividers sx={{ minHeight: 340 }}>
        {templateReason && <Alert severity="warning">{templateReason}</Alert>}
        {(fieldReason || !scopeReady) && <Alert severity="warning">{fieldReason || t("workingTarget.waiting")}</Alert>}
        {error && (
          <Alert severity="error" sx={{ mb: 2 }}>
            {error}
          </Alert>
        )}

        {editorMode === "formula" ? (
          <KpiFormulaEditor
            selectionKey={selectionKey}
            form={form}
            expression={generatedExpression}
            targetExpression={generatedTargetExpression}
            edit={previewEdit}
            onChange={(expr) => handleChange({ expression: expr })}
            onApplyTemplate={selection => {
              setTemplate({ origin: "formula", ...selection });
              setDraft(prev => ({ ...prev, expression: "", expressionCleared: false, fromFormulaTemplate: true }));
            }}
            projectId={projectId}
            modelId={modelId}
            measures={measures.filter(m => !measureReasons[m.id])}
            dimensions={dimensions}
            kpis={kpis}
            scope={scope}
            scopeReady={scopeReady}
            previewReady={expressionReady}
            validationReady={templateExpression ? expressionReady : scopeReady && !fieldReason}
            readOnly={!canEdit || !scopeReady}
          />
        ) : (
          <>
            {/* Live preview (shown on steps 0-3) */}
            {step < 4 && generatedExpression && (
              <Box sx={{ mb: 2 }}>
                <KpiPreviewCard
                  key={selectionKey}
                  form={form}
                  expression={generatedExpression}
                  targetExpression={generatedTargetExpression}
                  edit={previewEdit}
                  projectId={projectId}
                  modelId={modelId}
                  scope={scope}
                  scopeReady={expressionReady}
                />
              </Box>
            )}

            {step === 0 && (
              <KpiWizardStep1TypeInputs
                form={form}
                onChange={handleChange}
                measures={measures}
                measureReasons={measureReasons}
                generatedExpression={generatedExpression}
                expressionCleared={draft.expressionCleared}
                templateMapping={formulaTemplate ? {} : selectedIds}
                onTemplateMappingChange={(name, id) =>
                  template && setTemplate({ ...template, mapping: { ...template.mapping, [name]: id } })}
                offerComposite={editsComposite}
              />
            )}
            {step === 1 && (
              <KpiWizardStep2TargetDirection
                form={form}
                onChange={handleChange}
                measures={measures}
                measureReasons={measureReasons}
              />
            )}
            {step === 2 && (
              <KpiWizardStep3Thresholds
                form={form}
                projectId={projectId}
                modelId={modelId}
                savedBands={editKpi?.presentation_meta?.bands}
                onChange={handleChange}
              />
            )}
            {step === 3 && (
              <KpiWizardStep4Display
                form={form}
                onChange={handleChange}
                kpis={kpis}
                dimensions={dimensions}
                dimensionReasons={dimensionReasons}
                kpiReasons={kpiReasons}
              />
            )}
            {step === 4 && (
              <KpiWizardStep5Review
                form={form}
                kpis={kpis}
                generatedExpression={generatedExpression}
                generatedTargetExpression={editsAuthoredPriorPeriod ? "" : generatedTargetExpression}
                validation={validation}
                validationLoading={validationLoading}
              >
                {open && editKpi && (
                  <KpiLifecycle
                    kpi={editKpi}
                    projectId={projectId}
                    modelId={modelId}
                    canEdit={canEdit}
                    scope={scope}
                    scopeReady={scopeReady && !kpiReasons[editKpi.id]}
                    onSaved={onSaved}
                    onClose={onClose}
                  />
                )}
              </KpiWizardStep5Review>
            )}
          </>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2, justifyContent: "space-between" }}>
        <Button onClick={onClose}>{t("common.cancel")}</Button>
        <Box display="flex" gap={1}>
          {editorMode === "wizard" && step > 0 && (
            <Button onClick={() => setStep((s) => (s - 1) as WizardStep)}>
              {t("kpis.wizard.back")}
            </Button>
          )}
          {editorMode === "wizard" && step < 4 ? (
            <Button
              variant="contained"
              disabled={!canEnterStep(step + 1)}
              onClick={() => setStep((s) => (s + 1) as WizardStep)}
            >
              {t("kpis.wizard.next")}
            </Button>
          ) : (
            <Button
              variant="contained"
              disabled={saving || !canSubmit}
              onClick={handleSave}
            >
              {saving ? (
                <CircularProgress size={16} />
              ) : editMode ? (
                t("common.save")
              ) : (
                t("common.create")
              )}
            </Button>
          )}
        </Box>
      </DialogActions>
    </Dialog>
  );
}
