import { useBuilderStore } from "../../store/builderStore";
import { searchHighlightSx, useSearchFocus } from "../Builder/useSearchFocus";
import { Fragment, useEffect, useLayoutEffect, useRef, useId, useMemo, useState, type ReactNode } from "react";
import CompositeMeasureFields, { compositeProgramIsComplete } from "./CompositeMeasureFields";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ManagedInCatalogNote } from "./MetadataAuthority";
import { cardinalityFailureLabel, columnCardinality, shareLabel, shareTooltip } from "./columnCardinality";
import { useT } from "../../i18n";
import DefaultDateDimensionField, {
  InheritedDefaultDateField,
} from "./DefaultDateDimensionField";
import { compositePatchPayload, measureToPayload } from "./measureHistoryPayload";
import { blockedDeleteMessage } from "../../utils/impactAcknowledgement";
import { extractApiError } from "../../utils/extractApiError";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  FormHelperText,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { measuresApi } from "../../api/client";
import { recordCreate, recordUpdate, recordDelete } from "../Builder/emitDrawerHistory";
import { captureHistoryVisit } from "../Builder/useHistoryVisit";
import DrillThroughSetEditor from "./DrillThroughSetEditor";
import { useAllModelTables, useDimensions, useFieldCompatibility, useTargetAvailability, useMeasures, useModelSourceStatistics, useModels, useSources, useTableAttributes } from "../../api/hooks";
import type {
  Measure,
  CompositeProgram,
  MeasureCreate,
  MeasureFormatToken,
  SemiAdditiveBehavior,
  ValidateMeasureExpressionResponse,
} from "../../api/types";
import { isMeasureFormatToken, MEASURE_FORMAT_LABELS, MEASURE_FORMAT_TOKENS } from "../../api/measureFormat";
import { adaptiveGold, ui } from "../../theme/tokens";
import {
  RATIO_VARIANT_DEFAULT_FORMAT,
  TIME_VARIANT_DEFAULT_N,
  TIME_VARIANT_LABELS,
  isParametricVariant,
  isRatioVariant,
} from "../../constants/timeVariants";
import { useConfirm, useImpactConfirmedDelete } from "../Confirm";
import { impactAcknowledgementId, impactAcknowledgementMessage } from "../../utils/impactAcknowledgement";
import PersonaPicker from "../Persona/PersonaPicker";
import {
  summarizeMeasureCompatibility,
  type MeasureCompatibilitySummary,
} from "./measureCompatibility";
import MeasureRenameImpactDialog from "./MeasureRenameImpactDialog";
import MeasureKindSummary from "./MeasureKindSummary";
import {
  isCalculatedMeasure,
  isDerivedMeasure,
  isCompositeMeasure,
  isTimeVariantMeasure,
  MEASURE_TYPES as MEASURE_TYPE_TOKENS,
  type MeasureType,
} from "@tessallite/shared-ui/utils/measureKind";

const AGG_OPTIONS = [
  "sum",
  "avg",
  "count",
  "count_distinct",
  "min",
  "max",
] as const;

type FormatChoice = MeasureFormatToken | "" | { pattern: string };

function MeasureFormatField({ value, onChange, emptyLabel }: {
  value: FormatChoice;
  onChange: (value: FormatChoice) => void;
  emptyLabel: string;
}) {
  const t = useT();
  const labelId = useId();
  const custom = typeof value !== "string";
  return (
    <>
      <FormControl fullWidth margin="dense">
        <InputLabel id={labelId}>{t("measures.formatLabel")}</InputLabel>
        <Select
          labelId={labelId}
          value={custom ? "custom" : value}
          label={t("measures.formatLabel")}
          onChange={(event) => {
            const choice = event.target.value;
            if (choice === "custom") onChange({ pattern: "" });
            else if (choice === "" || isMeasureFormatToken(choice)) onChange(choice);
          }}
        >
          <MenuItem value="">{emptyLabel}</MenuItem>
          {MEASURE_FORMAT_TOKENS.map((token) => (
            <MenuItem key={token} value={token}>{t(MEASURE_FORMAT_LABELS[token])}</MenuItem>
          ))}
          <MenuItem value="custom">{t("measures.customFormat")}</MenuItem>
        </Select>
      </FormControl>
      {custom && (
        <TextField
          label={t("measures.formatPattern")}
          value={value.pattern}
          onChange={(event) => onChange({ pattern: event.target.value })}
          placeholder="#,##0.00;(#,##0.00)"
          inputProps={{ maxLength: 255 }}
          margin="dense"
          fullWidth
        />
      )}
    </>
  );
}

// Derivation only. Backing and time are separate properties of a measure.
const MEASURE_TYPES = MEASURE_TYPE_TOKENS.map((value) => ({
  value,
  label: `measureType.${value}`,
}));

// #10: "by_account" is not a supported behaviour and is no longer offered.
const SEMI_ADDITIVE_OPTIONS: {
  value: SemiAdditiveBehavior;
  label: string;
}[] = [
  { value: "last_non_empty", label: "semiAdditive.lastNonEmpty" },
  { value: "first_non_empty", label: "semiAdditive.firstNonEmpty" },
  { value: "avg_of_children", label: "semiAdditive.avgOfChildren" },
  { value: "min", label: "semiAdditive.min" },
  { value: "max", label: "semiAdditive.max" },
];

const CALC_AGG_MODES = [
  {
    value: "expression_as_written" as const,
    label: "calcAggMode.expressionAsWritten",
    description: "calcAggMode.expressionAsWrittenDesc",
  },
  {
    value: "per_row_then_aggregate" as const,
    label: "calcAggMode.perRowThenAggregate",
    description: "calcAggMode.perRowThenAggregateDesc",
  },
] as const;

function MeasureCompatibilityTooltip({
  summary,
  t,
}: {
  summary: MeasureCompatibilitySummary;
  t: (key: string, vars?: Record<string, string>) => string;
}) {
  let body: ReactNode;
  if (summary.state === "loading") {
    body = (
      <Typography variant="caption">
        {t("measures.compatibility.loading")}
      </Typography>
    );
  } else if (summary.state === "unavailable") {
    body = (
      <Typography variant="caption">
        {t("measures.compatibility.unavailable")}
      </Typography>
    );
  } else if (summary.compatibleDimensionNames.length > 0) {
    body = (
      <Box component="ul" sx={{ m: 0, pl: 2 }}>
        {summary.compatibleDimensionNames.map((name) => (
          <Box component="li" key={name}>
            <Typography variant="caption">{name}</Typography>
          </Box>
        ))}
      </Box>
    );
  } else {
    body = (
      <Typography variant="caption">
        {summary.limitation === "accessPolicyAggregateOnly"
          ? t("measures.compatibility.accessPolicyAggregateOnly")
          : t("measures.compatibility.noCompatibleDimensions")}
      </Typography>
    );
  }

  return (
    <Box sx={{ maxWidth: 280 }}>
      <Typography variant="caption" sx={{ display: "block", fontWeight: 700, mb: 0.5 }}>
        {t("measures.compatibility.title")}
      </Typography>
      {body}
    </Box>
  );
}

interface VariantCreatePlan {
  kind: string;
  n: number | null;
}

/**
 * The create payload of a time variant of `base`.
 *
 * A variant carries no calendar and no hierarchy of its own: a time
 * comparison follows the hierarchy on the report, and a calendar type is a
 * property of the date hierarchy (Bug-11016).
 */
export function variantPayload(
  base: Measure,
  plan: VariantCreatePlan,
  kindLabel?: string,
): MeasureCreate {
  // F-015-15: default the display name from the translated variant label
  // (e.g. "Revenue (YTD Prior Year)") rather than the raw kind token
  // ("Revenue (ytd_prior_year)").  The dialog seeds tvDisplay with the same
  // translated label on kind selection; this keeps the fallback correct even
  // when tvDisplay is empty at submit or the payload is built via an API path.
  return {
    name: `${base.name}_${plan.kind}`,
    display_name: `${base.display_name || base.name} (${kindLabel ?? plan.kind})`,
    description: base.description ?? null,
    display_folder: base.display_folder ?? null,
    source_table_id: base.source_table_id ?? undefined,
    source_column_name: base.source_column_name ?? undefined,
    user_defined_attribute_id: base.user_defined_attribute_id ?? undefined,
    measure_type: "standard",
    default_agg: (base.default_agg as MeasureCreate["default_agg"]) || "sum",
    data_type: base.data_type,
    format: base.format,
    variant_kind: plan.kind,
    variant_of_measure_id: base.id,
    variant_n: plan.n,
    // A variant has no date of its own: the server gives it its base
    // measure's default date dimension.
  };
}

export default function MeasuresPanel() {
  const { projectId, modelId } = useParams<{
    projectId: string;
    modelId: string;
  }>();
  const qc = useQueryClient();
  const t = useT();

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingMeasureId, setEditingMeasureId] = useState<string | null>(null);
  const [measName, setMeasName] = useState("");
  const [measDisplay, setMeasDisplay] = useState("");
  const [measDescription, setMeasDescription] = useState("");
  const [measFolder, setMeasFolder] = useState("");
  const [hiddenChoice, setMeasHidden] = useState<boolean>();
  const [measVariantWindow, setMeasVariantWindow] = useState("");
  const [measTableId, setMeasTableId] = useState("");
  const [measAttrId, setMeasAttrId] = useState("");
  const [pendingMeasureAttrName, setPendingMeasureAttrName] = useState<string | null>(null);
  const [measType, setMeasType] = useState<MeasureType>("standard");
  const [measComposite, setMeasComposite] = useState<CompositeProgram | null>(null);
  const [measExpression, setMeasExpression] = useState("");
  const [measCalcMode, setMeasCalcMode] =
    useState<"expression_as_written" | "per_row_then_aggregate">(
      "expression_as_written",
    );
  const [validationResult, setValidationResult] =
    useState<ValidateMeasureExpressionResponse | null>(null);
  const [validationLoading, setValidationLoading] = useState(false);
  const [sampleValue, setSampleValue] = useState<string | null>();
  const [sampleError, setSampleError] = useState<string | null>(null);
  const [sampleLoading, setSampleLoading] = useState(false);
  const [measAgg, setMeasAgg] =
    useState<MeasureCreate["default_agg"]>("sum");
  const [measDataType, setMeasDataType] = useState("numeric");
  const [measFormatChoice, setMeasFormat] = useState<FormatChoice>("");
  const measFormat = typeof measFormatChoice === "string" ? measFormatChoice : measFormatChoice.pattern;
  const [measAdditiveChoice, setMeasAdditiveChoice] = useState<boolean>();
  const [measSemiAdditive, setMeasSemiAdditive] = useState<SemiAdditiveBehavior | "">("");
  // Default date dimension (Bug-10929): one backing, a column or a
  // user-defined attribute of type date.
  const [measDateDimColId, setMeasDateDimColId] = useState("");
  const [measDateDimUdaId, setMeasDateDimUdaId] = useState("");
  const [crossModelSourceModelId, setCrossModelSourceModelId] = useState("");
  const [crossModelSourceMeasureId, setCrossModelSourceMeasureId] = useState("");
  const [expandedDrillId, setExpandedDrillId] = useState<string | null>(null);
  const availability = useTargetAvailability(projectId ?? "", modelId ?? "");
  const working = availability.working;
  const { personaId: compatibilityPersonaId, setPersonaId: setCompatibilityPersonaId } = working;
  const [tvDialogOpen, setTvDialogOpen] = useState(false);
  const [tvBaseMeasureId, setTvBaseMeasureId] = useState("");
  const [tvKind, setTvKind] = useState("");
  const [tvN, setTvN] = useState<number | "">("");
  const [tvName, setTvName] = useState("");
  const [tvDisplay, setTvDisplay] = useState("");
  const [tvNameEdited, setTvNameEdited] = useState(false);
  const [tvDisplayEdited, setTvDisplayEdited] = useState(false);
  const [tvDescription, setTvDescription] = useState("");
  const [tvFolder, setTvFolder] = useState("");
  const [tvFormatChoice, setTvFormat] = useState<FormatChoice>("");
  const tvFormat = typeof tvFormatChoice === "string" ? tvFormatChoice : tvFormatChoice.pattern;
  const [renameImpact, setRenameImpact] = useState<import("../../api/types").MeasureRenameImpactResponse | null>(null);
  const [renameImpactLoading, setRenameImpactLoading] = useState(false);
  const [renameImpactError, setRenameImpactError] = useState<string | null>(null);

  const canEdit = useCanAuthorModel();
  const catalogueScope = canEdit ? undefined : {
    ...working.scope,
    principalKey: working.ready ? working.scope.principalKey : null,
  };
  const catalogueModelId = canEdit || working.ready ? modelId! : "";
  const authoringModelId = canEdit ? modelId! : "";
  const measures = useMeasures(projectId!, catalogueModelId, catalogueScope);
  const searchFocusId = useSearchFocus("measure", !!measures.data);
  const dimensions = useDimensions(projectId!, catalogueModelId, catalogueScope);
  const sources = useSources(projectId!, authoringModelId);
  const sourceIds = (sources.data ?? []).map((s) => s.id);
  const allTables = useAllModelTables(projectId!, authoringModelId, sourceIds);
  const { columnStatsMap } = useModelSourceStatistics(projectId!, authoringModelId);
  const tableAttributes = useTableAttributes(projectId!, authoringModelId, measTableId);
  const selectedAttribute = (tableAttributes.data ?? []).find((a) => a.id === measAttrId);
  const projectModels = useModels(projectId!);
  const otherModels = useMemo(
    () => (projectModels.data ?? []).filter((m) => m.id !== modelId),
    [projectModels.data, modelId],
  );
  const [crossModelMeasures, setCrossModelMeasures] = useState<
    { id: string; name: string; display_name: string }[]
  >([]);
  useEffect(() => {
    if (!crossModelSourceModelId || !projectId) {
      setCrossModelMeasures([]);
      return;
    }
    let cancelled = false;
    measuresApi
      .list(projectId, crossModelSourceModelId)
      .then((list) => {
        if (!cancelled)
          setCrossModelMeasures(
            list.map((m) => ({ id: m.id, name: m.name, display_name: m.display_name ?? m.name })),
          );
      })
      .catch(() => {
        if (!cancelled) setCrossModelMeasures([]);
      });
    return () => {
      cancelled = true;
    };
  }, [crossModelSourceModelId, projectId]);

  const editingMeasure = useMemo(
    () => measures.data?.find((m) => m.id === editingMeasureId) ?? null,
    [measures.data, editingMeasureId],
  );
  const measHidden = hiddenChoice ?? editingMeasure?.declared_is_hidden ?? editingMeasure?.is_hidden ?? false;
  const isEditingVariant = !!editingMeasure && isTimeVariantMeasure(editingMeasure);
  const variantKind = isEditingVariant ? editingMeasure.variant_kind ?? "" : "";
  const requiresVariantWindow = isParametricVariant(variantKind);
  const canEditVariantWindow = requiresVariantWindow || variantKind === "cagr";
  const variantWindow = measVariantWindow === "" ? null : Number(measVariantWindow);
  const variantWindowChanged = canEditVariantWindow
    && variantWindow !== (editingMeasure?.variant_n ?? null);
  const invalidVariantWindow = variantWindowChanged && (variantWindow === null
    ? requiresVariantWindow
    : !Number.isInteger(variantWindow) || variantWindow < 1 || variantWindow > 1000);
  const canSetSemiAdditive = measType === "standard" && !isEditingVariant;
  const missingMeasureName = !measName.trim();
  const missingMeasureSource = canSetSemiAdditive && (
    crossModelSourceModelId ? !crossModelSourceMeasureId : !selectedAttribute && !measAttrId
  );
  const invalidWindowSize = isParametricVariant(tvKind) && (
    typeof tvN !== "number" || !Number.isInteger(tvN) || tvN < 1 || tvN > 1000
  );
  // A semi-additive behaviour works from the measure's default date dimension.
  const defaultDateMissing =
    canSetSemiAdditive &&
    !!measSemiAdditive &&
    !measDateDimColId &&
    !measDateDimUdaId;
  const compatibilityMeasureIds = useMemo(
    () => (measures.data ?? []).map((measure) => measure.id),
    [measures.data],
  );
  const compatibilityDimensions = useMemo(
    () => (dimensions.data ?? []).filter((dimension) => !dimension.is_hidden),
    [dimensions.data],
  );
  const compatibilityDimensionIds = useMemo(
    () => compatibilityDimensions.map((dimension) => dimension.id),
    [compatibilityDimensions],
  );
  const compatibilityQueryMeasureIds =
    dimensions.isLoading || dimensions.isError ? [] : compatibilityMeasureIds;
  const fieldCompatibility = useFieldCompatibility(
    projectId ?? "",
    modelId ?? "",
    compatibilityPersonaId,
    compatibilityQueryMeasureIds,
    compatibilityDimensionIds,
    { ...working.scope, principalKey: working.ready ? working.scope.principalKey : null },
  );
  const compatibilityLoading =
    compatibilityMeasureIds.length > 0 &&
    (dimensions.isLoading || fieldCompatibility.isLoading);
  const compatibilityUnavailable =
    compatibilityMeasureIds.length > 0 &&
    !compatibilityLoading &&
    (dimensions.isError || fieldCompatibility.isError || !fieldCompatibility.data);
  const compatibilityByMeasureId = useMemo(() => {
    const byMeasure = new Map<string, MeasureCompatibilitySummary>();
    for (const measureId of compatibilityMeasureIds) {
      byMeasure.set(
        measureId,
        summarizeMeasureCompatibility({
          measureId,
          matrix: fieldCompatibility.data,
          dimensions: compatibilityDimensions,
          loading: compatibilityLoading,
          unavailable: compatibilityUnavailable,
          personaScoped: !!compatibilityPersonaId,
        }),
      );
    }
    return byMeasure;
  }, [
    compatibilityMeasureIds,
    fieldCompatibility.data,
    compatibilityDimensions,
    compatibilityLoading,
    compatibilityUnavailable,
    compatibilityPersonaId,
  ]);

  // The service owns the list of time variants: the picker offers exactly the
  // kinds it returns, in its order, each with its eligibility and reason, so
  // an ineligible kind is disabled before the modeler fills the form.
  const tvAvailableVariants = useQuery({
    // Share the model's measure invalidation prefix, including undo and redo.
    queryKey: ["measures", projectId, modelId, "available-variants", tvBaseMeasureId],
    queryFn: () =>
      measuresApi.listAvailableVariants(projectId!, modelId!, tvBaseMeasureId),
    enabled: tvDialogOpen && Boolean(tvBaseMeasureId),
    staleTime: 30_000,
  });

  useEffect(() => {
    if (!pendingMeasureAttrName || !tableAttributes.data || availability.scoped) return;
    const match = tableAttributes.data.find(
      (a) => !a.is_user_defined && a.name === pendingMeasureAttrName,
    );
    if (match) {
      setMeasAttrId(match.id);
    }
    setPendingMeasureAttrName(null);
  }, [pendingMeasureAttrName, tableAttributes.data, availability.scoped]);

  useEffect(() => {
    if (availability.scoped || measType !== "calculated") {
      setValidationResult(null);
      setValidationLoading(false);
      return;
    }
    const expr = measExpression.trim();
    if (!expr) {
      setValidationResult(null);
      setValidationLoading(false);
      return;
    }
    setValidationResult(null);
    setValidationLoading(true);
    let cancelled = false;
    const handle = setTimeout(async () => {
      try {
        const res = await measuresApi.validateExpression(projectId!, modelId!, {
          expression: expr,
          calc_agg_mode: measCalcMode,
          self_measure_id: editingMeasureId,
        });
        if (!cancelled) setValidationResult(res);
      } catch (err) {
        if (!cancelled) {
          setValidationResult({
            valid: false,
            referenced_measure_ids: [],
            referenced_measure_names: [],
            error: err instanceof Error ? err.message : t("measures.validationFailed"),
          });
        }
      } finally {
        if (!cancelled) setValidationLoading(false);
      }
    }, 400);
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [measType, measExpression, measCalcMode, projectId, modelId, editingMeasureId, availability.contextKey, availability.scoped]);

  function buildMeasurePayload(): MeasureCreate {
    if (measType === "composite") {
      // Lane 4: a composite measure is defined only by its program.
      return {
        name: measName.trim(),
        display_name: measDisplay || measName.trim(),
        description: measDescription.trim() ? measDescription.trim() : null,
        display_folder: measFolder.trim() ? measFolder.trim() : null,
        format: measFormat || null,
        is_hidden: measHidden,
        measure_type: "composite",
        composite_program: measComposite,
        default_agg: "sum",
      };
    }
    return {
      name: measName.trim(),
      display_name: measDisplay || measName.trim(),
      description: measDescription.trim() ? measDescription.trim() : null,
      display_folder: measFolder.trim() ? measFolder.trim() : null,
      source_table_id:
        measType === "standard" && selectedAttribute && !selectedAttribute.is_user_defined
          ? measTableId || undefined
          : undefined,
      source_column_name:
        measType === "standard" && selectedAttribute && !selectedAttribute.is_user_defined
          ? selectedAttribute.name
          : undefined,
      user_defined_attribute_id:
        measType === "standard" && selectedAttribute && selectedAttribute.is_user_defined
          ? measAttrId
          : undefined,
      measure_type: measType,
      expression: measType === "calculated" ? measExpression : undefined,
      calc_agg_mode: measType === "calculated" ? measCalcMode : undefined,
      default_agg: measAgg,
      data_type: measDataType,
      format: measFormat || null,
      is_hidden: measHidden,
      ...(canSetSemiAdditive && measAdditiveChoice !== undefined ? { is_additive: measAdditiveChoice } : {}),
      semi_additive_behavior: canSetSemiAdditive ? measSemiAdditive || null : null,
      // #10: by_account (the only consumer of the account column) is no longer
      // authorable, so this is never set from the editor.
      semi_additive_account_column_id: null,
      date_dimension_column_id: measDateDimColId || null,
      date_dimension_uda_id: measDateDimUdaId || null,
      cross_model_source_model_id: crossModelSourceModelId || null,
      cross_model_source_measure_id: crossModelSourceMeasureId || null,
    };
  }

  const createMeas = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("measure", undefined);
      const payload = buildMeasurePayload();
      const created = await measuresApi.create(projectId!, modelId!, payload);
      return { created, payload };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ created, payload }, _variables, visit) => {
      // Bug-8227: record the create so undo removes it / redo re-creates it.
      recordCreate(visit, "measure", created.id, payload as unknown as Record<string, unknown>);
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      setDialogOpen(false);
    },
  });

  const createTv = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("measure", undefined);
      const base = (measures.data ?? []).find((m) => m.id === tvBaseMeasureId);
      if (!base) throw new Error(t("measures.baseMeasureNotFound"));
      if (invalidWindowSize) throw new Error(t("measures.variantWindowSizeRequired"));
      const n = isParametricVariant(tvKind) && typeof tvN === "number" ? tvN : null;
      const payload = variantPayload(base, { kind: tvKind, n }, t(TIME_VARIANT_LABELS[tvKind] ?? tvKind));
      if (tvName) payload.name = tvName;
      if (tvDisplay) payload.display_name = tvDisplay;
      if (tvDescription.trim()) payload.description = tvDescription.trim();
      if (tvFolder.trim()) payload.display_folder = tvFolder.trim();
      if (tvFormat) payload.format = tvFormat;
      const created = await measuresApi.create(projectId!, modelId!, payload);
      return { created, payload };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: ({ created, payload }, _variables, visit) => {
      // Bug-8227: time-variant create is a drawer-authored measure create that
      // must be undoable (Fable review finding 2 — missing history entry).
      recordCreate(visit, "measure", created.id, payload as unknown as Record<string, unknown>);
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      setTvDialogOpen(false);
    },
  });

  const confirm = useConfirm();
  const updateMeas = useMutation({
    mutationFn: async () => {
      availability.assertAvailable("measure", editingMeasureId);
      const payload = isEditingVariant
        ? {
            name: measName.trim(),
            display_name: measDisplay || measName.trim(),
            description: measDescription.trim() || null,
            display_folder: measFolder.trim() || null,
            format: measFormat || null,
            is_hidden: measHidden,
            ...(variantWindowChanged ? { variant_n: variantWindow } : {}),
          }
        : measType === "composite"
          ? // Bug-10503: PATCH rejects any other field on a composite.
            compositePatchPayload(buildMeasurePayload() as unknown as Record<string, unknown>)
          : buildMeasurePayload();
      // Bug-8227: capture the prior definition BEFORE the write so undo can
      // PATCH the measure back to its previous field values (S5: undoing a
      // calculated-measure formula change is the most consequential edit).
      const prior = (measures.data ?? []).find((m) => m.id === editingMeasureId);
      const priorDefinition = prior ? measureToPayload(prior) : null;
      if (hiddenChoice === undefined || priorDefinition?.is_hidden === measHidden) {
        delete (payload as Partial<MeasureCreate>).is_hidden;
        if (priorDefinition) delete priorDefinition.is_hidden;
      }
      // Undo a variant edit with the same mutable fields as the forward PATCH.
      const priorPayload = isEditingVariant && priorDefinition
        ? Object.fromEntries(Object.keys(payload).map((key) => [key, priorDefinition[key]]))
        : priorDefinition;
      const metadataKeys = new Set(["name", "display_name", "description", "display_folder", "format", "is_hidden"]);
      const contextKey = availability.contextKey;
      const assertScope = () => {
        if (availability.scoped && (!priorPayload || Object.entries(payload).some(([key, value]) =>
          !metadataKeys.has(key) && JSON.stringify(value ?? null) !== JSON.stringify(priorPayload[key] ?? null))))
          availability.assertAvailable("measure", undefined);
      };
      assertScope();
      try {
        await measuresApi.update(projectId!, modelId!, editingMeasureId!, payload);
      } catch (err) {
        // Changing or clearing the Default date dimension of a measure that
        // has time variants: the service states what happens to them and
        // waits for a confirmation before it applies the change.
        const warning = impactAcknowledgementMessage(err);
        const analysisId = impactAcknowledgementId(err);
        if (warning === null || analysisId === null) throw err;
        const confirmed = await confirm({
          title: t("measures.defaultDateChangeConfirmTitle"),
          message: warning,
          confirmLabel: t("measures.defaultDateChangeConfirmButton"),
        });
        if (!confirmed) return null;
      // Bug-11142: the scope is checked again after the confirmation dialog.
        availability.assertCurrent(contextKey);
        assertScope();
        await measuresApi.update(projectId!, modelId!, editingMeasureId!, payload, {
          impactAnalysisIds: [analysisId],
        });
      }
      return { id: editingMeasureId!, payload, priorPayload };
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (result, _variables, visit) => {
      // null: the modeller did not confirm; the dialog stays open, unchanged.
      if (result === null) return;
      const { id, payload, priorPayload } = result;
      if (priorPayload) {
        recordUpdate(
          visit,
          "measure",
          id,
          priorPayload,
          payload as unknown as Record<string, unknown>,
        );
      }
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
      qc.invalidateQueries({ queryKey: ["drillThroughSet", projectId, modelId, id] });
      qc.invalidateQueries({ queryKey: ["drillJoinPaths", projectId, modelId, id] });
      setDialogOpen(false);
      setEditingMeasureId(null);
    },
  });

  const sampleGeneration = useRef(0);
  useLayoutEffect(() => {
    setSampleValue(undefined);
    setSampleError(null);
    setSampleLoading(false);
    return () => { sampleGeneration.current += 1; };
  }, [projectId, modelId, editingMeasureId, dialogOpen, measName, measType,
    measExpression, measCalcMode, measAgg, measComposite, availability.contextKey]);

  async function handleShowSample() {
    if (sampleLoading) return;
    const generation = ++sampleGeneration.current;
    setSampleLoading(true);
    setSampleValue(undefined);
    setSampleError(null);
    try {
      if (measType === "calculated") {
        const res = await measuresApi.validateExpression(projectId!, modelId!, {
          expression: measExpression,
          self_measure_id: editingMeasureId,
          calc_agg_mode: measCalcMode,
          default_agg: measAgg,
          measure_name: measName.trim() || null,
          sample: true,
        });
        if (generation !== sampleGeneration.current) return;
        if (!res.valid) {
          setSampleError(res.error ?? t("measures.validationFailed"));
        } else if (res.sample_error) {
          setSampleError(res.sample_error);
        } else {
          setSampleValue(res.sample_value ?? null);
        }
      } else if (measType === "composite" && measComposite) {
        const res = await measuresApi.validateComposite(projectId!, modelId!, {
          composite_program: measComposite,
          measure_name: measName.trim() || null,
          sample: true,
        });
        if (generation !== sampleGeneration.current) return;
        if (!res.valid) {
          setSampleError(res.error ?? t("measures.sampleFailed"));
        } else if (res.sample_error) {
          setSampleError(res.sample_error);
        } else {
          setSampleValue(res.sample_value ?? null);
        }
      }
    } catch (err) {
      if (generation !== sampleGeneration.current) return;
      setSampleError(extractApiError(err, t("measures.sampleFailed")));
    } finally {
      if (generation === sampleGeneration.current) setSampleLoading(false);
    }
  }

  async function handleMeasureSave() {
    if (!availability.allows("measure", editingMeasureId) || invalidVariantWindow) return;
    const contextKey = availability.contextKey;
    const originalName = editingMeasure?.name;
    const candidate = measName.trim();
    if (!editingMeasureId || !originalName || candidate === originalName) {
      updateMeas.mutate();
      return;
    }
    setRenameImpactError(null);
    setRenameImpactLoading(true);
    try {
      const impact = await measuresApi.renameImpact(
        projectId!,
        modelId!,
        editingMeasureId,
        candidate,
      );
      availability.assertCurrent(contextKey);
      setRenameImpact(impact);
    } catch (err) {
      setRenameImpactError(
        err instanceof Error ? err.message : t("measures.renameImpact.loadFailed"),
      );
    } finally {
      setRenameImpactLoading(false);
    }
  }

  const confirmedDelete = useImpactConfirmedDelete();
  const deleteMeas = useMutation({
    // Carry the full measure through so the undo entry can re-create it from
    // its prior definition after the delete confirms (Bug-8227).
    mutationFn: async (measure: Measure) => {
      const contextKey = availability.contextKey;
      const assertScope = () => {
        availability.assertAvailable("measure", measure.id);
        (measures.data ?? []).filter((m) => m.variant_of_measure_id === measure.id)
          .forEach((m) => availability.assertAvailable("measure", m.id));
      };
      // The service may ask for a confirmation of what the delete does to
      // other objects; null: the modeller did not confirm, nothing changed.
      // Bug-11142: the scope is checked on every send, including the one
      // after the confirmation dialog.
      const deleted = await confirmedDelete((options) => {
        if (options) availability.assertCurrent(contextKey);
        assertScope();
        return measuresApi.delete(projectId!, modelId!, measure.id, options);
      });
      return deleted ? measure : null;
    },
    onMutate: () => captureHistoryVisit(),
    onSuccess: (measure, _measure, visit) => {
      if (measure === null) return;
      recordDelete(
        visit,
        "measure",
        measure.id,
        measureToPayload(measure),
      );
      qc.invalidateQueries({ queryKey: ["measures", projectId, modelId] });
    },
  });

  async function handleDeleteMeas(measure: Measure) {
    const contextKey = availability.contextKey;
    const dependents = (measures.data ?? []).filter(
      (m) => m.variant_of_measure_id === measure.id,
    );
    const ok = await confirm({
      title: t("measures.deleteMeasureTitle"),
      message:
        dependents.length > 0 ? (
          <span>
            {t("measures.deleteVariants", { name: measure.name, count: dependents.length })}
            <br />
            <Typography variant="caption" color="text.secondary">
              {dependents.map((d) => d.name).join(", ")}
            </Typography>
            <br />
            {t("measures.aggregatesNeedRevalidation")}
          </span>
        ) : (
          <span>
            {t("measures.deleteConfirm", { name: measure.name })}
          </span>
        ),
      confirmLabel: t("measures.deleteMeasureConfirmLabel"),
    });
    if (ok) {
      try { availability.assertCurrent(contextKey); deleteMeas.mutate(measure); }
      catch (err) { useBuilderStore.getState().setGlobalMessage(err instanceof Error ? err.message : t("workingTarget.changed"), "info"); }
    }
  }

  function tableLabel(tableId: string | null) {
    if (!tableId) return null;
    const t = allTables.data?.find((t) => t.id === tableId);
    return t?.alias ?? t?.display_name ?? null;
  }

  function openDialog() {
    setEditingMeasureId(null);
    setMeasName("");
    setMeasDisplay("");
    setMeasDescription("");
    setMeasFolder("");
    setMeasHidden(undefined);
    setMeasVariantWindow("");
    setSampleValue(undefined);
    setSampleError(null);
    setMeasTableId("");
    setMeasAttrId("");
    setPendingMeasureAttrName(null);
    setMeasType("standard");
    // Bug-10503: a new measure must not inherit the last edited program.
    setMeasComposite(null);
    setMeasExpression("");
    setMeasCalcMode("expression_as_written");
    setValidationResult(null);
    setMeasAgg("sum");
    setMeasDataType("numeric");
    setMeasFormat("");
    setMeasAdditiveChoice(undefined);
    setMeasSemiAdditive("");
    setMeasDateDimColId("");
    setMeasDateDimUdaId("");
    setCrossModelSourceModelId("");
    setCrossModelSourceMeasureId("");
    setTvBaseMeasureId("");
    setTvKind("");
    setTvN("");
    createMeas.reset();
    updateMeas.reset();
    setDialogOpen(true);
  }

  function openTvDialog() {
    setTvBaseMeasureId("");
    setTvKind("");
    setTvN("");
    setTvName("");
    setTvDisplay("");
    setTvNameEdited(false);
    setTvDisplayEdited(false);
    setTvDescription("");
    setTvFolder("");
    setTvFormat("");
    createTv.reset();
    setTvDialogOpen(true);
  }

  function openEditDialog(measureId: string) {
    if (!availability.allows("measure", measureId)) return;
    const measure = measures.data?.find((m) => m.id === measureId);
    if (!measure) return;
    setEditingMeasureId(measure.id);
    setMeasName(measure.name);
    setMeasDisplay(
      measure.display_name && measure.display_name !== measure.name ? measure.display_name : "",
    );
    setMeasDescription(measure.description ?? "");
    setMeasFolder(measure.display_folder ?? "");
    setMeasHidden(undefined);
    setMeasVariantWindow(measure.variant_n?.toString() ?? "");
    setSampleValue(undefined);
    setSampleError(null);
    setMeasTableId(measure.source_table_id ?? "");
    if (measure.user_defined_attribute_id) {
      setMeasAttrId(measure.user_defined_attribute_id);
      setPendingMeasureAttrName(null);
    } else {
      setMeasAttrId(measure.source_column_id ?? "");
      setPendingMeasureAttrName(measure.source_column_id || availability.scoped ? null : measure.source_column_name ?? null);
    }
    setMeasType(measure.measure_type || "standard");
    setMeasComposite(measure.composite_program ?? null);
    setMeasExpression(measure.expression ?? "");
    setMeasCalcMode(measure.calc_agg_mode ?? "expression_as_written");
    setValidationResult(null);
    setMeasAgg((measure.default_agg as MeasureCreate["default_agg"]) || "sum");
    setMeasDataType(measure.data_type || "numeric");
    const format = measure.format || "";
    if (!format) setMeasFormat("");
    else if (isMeasureFormatToken(format)) setMeasFormat(format);
    else setMeasFormat({ pattern: format });
    setMeasAdditiveChoice(undefined);
    setMeasSemiAdditive((measure.semi_additive_behavior as SemiAdditiveBehavior) || "");
    setMeasDateDimColId(measure.date_dimension_column_id ?? "");
    setMeasDateDimUdaId(measure.date_dimension_uda_id ?? "");
    setCrossModelSourceModelId(measure.cross_model_source_model_id ?? "");
    setCrossModelSourceMeasureId(measure.cross_model_source_measure_id ?? "");
    createMeas.reset();
    updateMeas.reset();
    setDialogOpen(true);
  }

  return (
    <Box>
      {deleteMeas.isError && (
        <Alert severity="error" sx={{ mb: 1 }}>
          {blockedDeleteMessage(deleteMeas.error, t) ?? extractApiError(deleteMeas.error, t("errors.requestFailed"))}
        </Alert>
      )}
      <Box display="flex" alignItems="center" mb={1.5}>
        <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
          {t("measures.description")}
        </Typography>
        <Box sx={{ ml: 1, flexShrink: 0 }}>
          <PersonaPicker
            projectId={projectId ?? ""}
            modelId={modelId ?? ""}
            value={compatibilityPersonaId}
            onChange={setCompatibilityPersonaId}
            factGroupValue={working.factGroupId}
            onFactGroupChange={working.setFactGroupId}
            principalKey={working.scope.principalKey}
            disabled={!working.scope.principalKey}
            label={t("measures.compatibility.personaLabel")}
          />
        </Box>
        {canEdit && (
          <Button
            size="small"
            variant="contained"
            startIcon={<AddIcon />}
            onClick={openDialog}
            sx={{ ml: 1, whiteSpace: "nowrap" }}
          >
            {t("measures.add")}
          </Button>
        )}
        {canEdit && (
          <Button
            size="small"
            variant="outlined"
            startIcon={<AddIcon />}
            onClick={openTvDialog}
            sx={{ ml: 1, whiteSpace: "nowrap" }}
          >
            {t("measures.addTimeVariant")}
          </Button>
        )}
      </Box>

      {!canEdit && !working.ready ? (
        <Alert severity={working.loading ? "info" : "warning"}>
          {t(working.loading ? "persona.choicesLoading" : "persona.scopeNotReady")}
        </Alert>
      ) : measures.isError ? (
        <Alert severity="error">
          {extractApiError(measures.error, t("errors.requestFailed"))}
        </Alert>
      ) : measures.isLoading ? (
        <CircularProgress size={20} />
      ) : (
        <TableContainer component={Paper} variant="outlined">
          <Table size="small">
            <TableHead>
              <TableRow sx={{ bgcolor: ui.tableHeaderBg }}>
                <TableCell><strong>{t("measures.name")}</strong></TableCell>
                <TableCell><strong>{t("measures.source")}</strong></TableCell>
                <TableCell><strong>{t("measures.type")}</strong></TableCell>
                <TableCell><strong>{t("measures.agg")}</strong></TableCell>
                <TableCell><strong>{t("measures.format")}</strong></TableCell>
                <TableCell><strong>{t("measures.additive")}</strong></TableCell>
                <TableCell><strong>{t("measures.variant")}</strong></TableCell>
                {canEdit && <TableCell />}
              </TableRow>
            </TableHead>
            <TableBody>
              {measures.data?.map((m) => (
                <Fragment key={m.id}>
                <TableRow data-search-id={m.id} aria-disabled={!availability.allows("measure", m.id)} title={availability.reason("measure", m.id)}
                  sx={{ filter: availability.allows("measure", m.id) ? undefined : "grayscale(1)", opacity: availability.allows("measure", m.id) ? 1 : 0.45, ...(searchFocusId === m.id ? searchHighlightSx : {}) }}>
                  <TableCell>
                    <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                      {canEdit && !isDerivedMeasure(m) && (
                        <Tooltip title={t("measures.drillThroughTooltip")}>
                          <IconButton
                            size="small"
                            onClick={() =>
                              setExpandedDrillId(
                                expandedDrillId === m.id ? null : m.id,
                              )
                            }
                          >
                            {expandedDrillId === m.id ? (
                              <ExpandMoreIcon fontSize="small" />
                            ) : (
                              <ChevronRightIcon fontSize="small" />
                            )}
                          </IconButton>
                        </Tooltip>
                      )}
                      <Typography variant="body2" fontWeight={500}>
                        {m.name}
                      </Typography>
                      {isCalculatedMeasure(m) && (
                        <Tooltip
                          title={
                            m.calc_agg_mode === "per_row_then_aggregate"
                              ? t("measures.formulaEvalPerRow")
                              : t("measures.formulaEvalAtAggTime")
                          }
                        >
                          <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.purpleBg, color: ui.purple, fontWeight: 600, fontSize: 10 }}>{t("measures.typeFormula")}</Typography>
                        </Tooltip>
                      )}
                      {m.is_invalid && (
                        <Tooltip title={m.invalid_reason || t("measures.invalidMeasure")}>
                          <ErrorOutlineIcon sx={{ fontSize: 16, color: ui.red }} />
                        </Tooltip>
                      )}
                      <Tooltip
                        title={
                          <MeasureCompatibilityTooltip
                            summary={
                              compatibilityByMeasureId.get(m.id) ??
                              summarizeMeasureCompatibility({
                                measureId: m.id,
                                matrix: fieldCompatibility.data,
                                dimensions: compatibilityDimensions,
                                loading: compatibilityLoading,
                                unavailable: compatibilityUnavailable,
                                personaScoped: !!compatibilityPersonaId,
                              })
                            }
                            t={t}
                          />
                        }
                        arrow
                      >
                        <IconButton
                          size="small"
                          aria-label={t("measures.compatibility.ariaLabel", {
                            name: m.display_name || m.name,
                          })}
                          sx={{ p: 0.25, color: "text.secondary" }}
                        >
                          <InfoOutlinedIcon sx={{ fontSize: 15 }} />
                        </IconButton>
                      </Tooltip>
                    </Box>
                    {m.display_name !== m.name && (
                      <Typography variant="caption" color="text.secondary">
                        {m.display_name}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    {m.source_column_name || m.user_defined_attribute_name ? (
                      <Typography variant="caption" sx={{ fontFamily: "monospace", fontSize: 11, color: m.user_defined_attribute_name ? ui.purple : ui.muted }}>
                        {`${tableLabel(m.source_table_id) ?? ""}.${m.user_defined_attribute_name ?? m.source_column_name}`}
                      </Typography>
                    ) : m.expression ? (
                      <Typography variant="caption" sx={{ fontStyle: "italic", color: ui.purple, fontSize: 11 }}>{t("measures.typeFormula")}</Typography>
                    ) : (
                      <Typography variant="caption" color="text.secondary">{t("common.na")}</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    {(() => {
                      const cs = m.source_column_id ? columnStatsMap[m.source_column_id] : undefined;
                      const card = cs ? columnCardinality(cs) : null;
                      const showShare = card?.share != null;
                      const failureLabel = card ? cardinalityFailureLabel(t, card) : null;
                      return (
                        <Box
                          sx={{
                            display: "inline-flex",
                            alignItems: "center",
                            gap: 0.5,
                            flexWrap: "wrap",
                          }}
                        >
                          <Typography variant="caption" color="text.secondary" sx={{ fontSize: 11 }}>
                            {cs?.data_type ?? m.data_type ?? t("common.na")}
                            {cs && card && showShare && !failureLabel ? (
                              <Tooltip title={shareTooltip(t, cs, card)}>
                                <span>{` (${shareLabel(t, card)})`}</span>
                              </Tooltip>
                            ) : ""}
                          </Typography>
                          {cs && card && failureLabel && (
                            <Tooltip title={shareTooltip(t, cs, card)}>
                              <Box
                                component="span"
                                sx={{ display: "inline-flex", alignItems: "center", gap: 0.5, flexWrap: "wrap" }}
                              >
                                {showShare && (
                                  <Typography component="span" variant="caption" sx={{ fontSize: 11, color: ui.red }}>
                                    {`(${shareLabel(t, card)})`}
                                  </Typography>
                                )}
                                <Typography
                                  component="span"
                                  variant="caption"
                                  sx={{
                                    px: 0.5,
                                    py: 0.125,
                                    borderRadius: 0.5,
                                    bgcolor: ui.redBg,
                                    color: ui.red,
                                    fontWeight: 500,
                                    fontSize: 10,
                                  }}
                                >
                                  {failureLabel}
                                </Typography>
                              </Box>
                            </Tooltip>
                          )}
                        </Box>
                      );
                    })()}
                  </TableCell>
                  <TableCell>
                    <Typography component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.greenBg, color: ui.green, fontWeight: 600, fontSize: 11 }}>{m.default_agg}</Typography>
                  </TableCell>
                  <TableCell>
                    {m.format ? (
                      <Typography variant="caption" sx={{ color: ui.muted, fontSize: 11 }}>{m.format}</Typography>
                    ) : (
                      <Typography variant="caption" color="text.secondary">{t("common.na")}</Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography variant="caption" sx={{ fontWeight: 500, fontSize: 11, color: m.is_additive ? ui.green : adaptiveGold }}>{m.is_additive ? t("common.yes") : t("common.no")}</Typography>
                  </TableCell>
                  <TableCell>
                    {m.variant_kind ? (
                      <Typography variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, bgcolor: ui.goldBg, color: adaptiveGold, fontSize: 11 }}>
                        {m.variant_n != null ? `${m.variant_kind} (n=${m.variant_n})` : m.variant_kind}
                      </Typography>
                    ) : (
                      <Typography variant="caption" color="text.secondary">{t("common.na")}</Typography>
                    )}
                  </TableCell>
                  {canEdit && (
                  <TableCell align="right">
                    <Tooltip title={t("common.edit")}>
                      <IconButton
                        size="small"
                        disabled={!availability.allows("measure", m.id)}
                        onClick={() => openEditDialog(m.id)}
                      >
                        <EditIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                    <Tooltip title={t("common.delete")}>
                      <IconButton
                        size="small"
                        disabled={!availability.allows("measure", m.id)}
                        onClick={() => handleDeleteMeas(m)}
                      >
                        <DeleteIcon fontSize="small" />
                      </IconButton>
                    </Tooltip>
                  </TableCell>
                  )}
                </TableRow>
                {expandedDrillId === m.id && (
                  <TableRow>
                    <TableCell colSpan={canEdit ? 8 : 7} sx={{ p: 0, borderBottom: 0 }}>
                      <DrillThroughSetEditor
                        projectId={projectId!}
                        modelId={modelId!}
                        measure={m}
                        tables={allTables.data ?? []}
                      />
                    </TableCell>
                  </TableRow>
                )}
                </Fragment>
              ))}
              {measures.data?.length === 0 && (
                <TableRow>
                  <TableCell colSpan={canEdit ? 8 : 7}>
                    <Typography variant="body2" color="text.secondary">
                      {t("measures.none")}
                    </Typography>
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>{editingMeasureId ? t("measures.editMeasure") : t("measures.addMeasure")}</DialogTitle>
        <DialogContent>
          {availability.scoped && <Alert severity="info">{t("workingTarget.draft")}</Alert>}
          {isEditingVariant && (() => {
            const baseMeasure = measures.data?.find(
              (m) => m.id === editingMeasure?.variant_of_measure_id,
            );
            const vKindLabel = t(TIME_VARIANT_LABELS[variantKind] ?? variantKind);
            return (
              <>
                <Alert severity="info" sx={{ mt: 1 }}>
                  {t("measures.variantEditInfo", { name: baseMeasure?.name ?? "" })}
                </Alert>
                <Box sx={{ display: "flex", gap: 2, mt: 1 }}>
                  <TextField
                    label={t("measures.variantTypeLabel")}
                    fullWidth
                    margin="dense"
                    value={vKindLabel}
                    InputProps={{ readOnly: true }}
                  />
                  {canEditVariantWindow && (
                    <TextField
                      label={t("measures.windowSize")}
                      type="number"
                      margin="dense"
                      value={measVariantWindow}
                      onChange={(event) => setMeasVariantWindow(event.target.value)}
                      inputProps={{ min: 1, max: 1000, step: 1 }}
                      error={invalidVariantWindow}
                      helperText={invalidVariantWindow ? t("measures.windowSizeRange") : undefined}
                      fullWidth
                    />
                  )}
                </Box>
              </>
            );
          })()}
          <TextField
            label={t("measures.nameLabel")}
            fullWidth
            margin="normal"
            value={measName}
            onChange={(e) => setMeasName(e.target.value)}
            autoFocus
            error={missingMeasureName && dialogOpen}
            helperText={missingMeasureName ? t("measures.nameHelper") : ""}
          />
          <TextField
            label={t("common.displayName")}
            fullWidth
            margin="normal"
            value={measDisplay}
            onChange={(e) => setMeasDisplay(e.target.value)}
          />
          <TextField
            label={t("measures.businessDescription")}
            fullWidth
            margin="normal"
            multiline
            minRows={2}
            maxRows={6}
            value={measDescription}
            onChange={(e) => setMeasDescription(e.target.value)}
            placeholder={t("measures.businessDescriptionPlaceholder")}
          />
          <ManagedInCatalogNote projectId={projectId} property="description" />
          <TextField
            label={t("measures.displayFolder")}
            fullWidth
            margin="normal"
            value={measFolder}
            onChange={(e) => setMeasFolder(e.target.value)}
            placeholder={t("measures.displayFolderPlaceholder")}
          />
          <FormControlLabel
            control={
              <Switch
                checked={measHidden}
                onChange={(e) => setMeasHidden(e.target.checked)}
              />
            }
            label={t("measures.hideFromReports")}
            sx={{ mt: 0.5 }}
          />
          <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>
            {t("measures.hideFromReportsHelp")}
            {editingMeasure?.source_is_hidden && <> {t("measures.sourceHidden")}</>}
          </Typography>

          {measType === "standard" && (<>
          <Typography variant="subtitle2" sx={{ mt: 2, mb: 0.5 }}>
            {t("measures.sourceColumn")}
          </Typography>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.tableLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.tableLabel") }}
              value={measTableId}
              label={t("measures.tableLabel")}
              onChange={(e) => {
                setMeasTableId(e.target.value);
                setMeasAttrId("");
                setPendingMeasureAttrName(null);
              }}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {allTables.data?.filter((t) => t.table_type === "fact" || t.id === measTableId).map((t) => (
                <MenuItem key={t.id} value={t.id} disabled={t.table_type !== "fact" || !availability.allows("table", t.id, true)}>
                  {t.alias ?? t.display_name} ({t.physical_name})
                </MenuItem>
              ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense" disabled={!measTableId}>
            <InputLabel>{t("measures.attributeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.attributeLabel") }}
              value={measAttrId}
              label={t("measures.attributeLabel")}
              onChange={(e) => setMeasAttrId(e.target.value)}
            >
              <MenuItem value="">{t("common.none")}</MenuItem>
              {tableAttributes.data?.map((attr) => (
                <MenuItem key={attr.id} value={attr.id} disabled={!availability.allows(attr.is_user_defined ? "user_defined_attribute" : "column", attr.id)}>
                  {attr.is_user_defined ? `fx ${attr.name}` : attr.name}
                </MenuItem>
              ))}
              {tableAttributes.isLoading && (
                <MenuItem value="" disabled>
                  <CircularProgress size={14} sx={{ mr: 1 }} /> {t("measures.loadingAttributes")}
                </MenuItem>
              )}
            </Select>
          </FormControl>
          </>)}

          <Typography variant="subtitle2" sx={{ mt: 2, mb: 0.5 }}>
            {t("measures.definitionTitle")}
          </Typography>
          <MeasureKindSummary
            measure={{
              measure_type: measType,
              user_defined_attribute_id: measType === "standard" && selectedAttribute?.is_user_defined ? measAttrId : null,
              variant_kind: editingMeasure?.variant_kind ?? null,
              variant_of_measure_id: editingMeasure?.variant_of_measure_id ?? null,
            }}
          />
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.typeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.typeLabel") }}
              value={measType}
              label={t("measures.typeLabel")}
              onChange={(e) => setMeasType(e.target.value as MeasureType)}
              disabled={!!editingMeasureId}
            >
              {MEASURE_TYPES.map((mt) => (
                <MenuItem key={mt.value} value={mt.value}>
                  {t(mt.label)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          {measType === "composite" && (
            <CompositeMeasureFields
              projectId={projectId!}
              homeModelId={modelId!}
              value={measComposite}
              onChange={setMeasComposite}
            />
          )}

          {measType === "calculated" && (
            <>
              <TextField
                label={t("measures.expressionLabel")}
                fullWidth
                margin="dense"
                multiline
                minRows={2}
                maxRows={6}
                value={measExpression}
                onChange={(e) => setMeasExpression(e.target.value)}
                placeholder={t("measures.expressionPlaceholder")}
                helperText={
                  t("measures.expressionHelper")
                }
                error={
                  !!validationResult && !validationResult.valid && !validationLoading
                }
              />
              <ManagedInCatalogNote projectId={projectId} property="formula" />
              {validationLoading && (
                <Typography variant="caption" color="text.secondary">
                  <CircularProgress size={10} sx={{ mr: 0.5 }} /> {t("measures.validating")}
                </Typography>
              )}
              {validationResult && !validationLoading && (
                <Box sx={{ mt: 0.5, mb: 1 }}>
                  {validationResult.valid ? (
                    <Alert severity="success" sx={{ py: 0 }}>
                      {t("measures.expressionValid")}
                      {validationResult.referenced_measure_names.length > 0 && (
                        <Box
                          sx={{ mt: 0.5, display: "flex", flexWrap: "wrap", gap: 0.5 }}
                        >
                          <Typography variant="caption" sx={{ mr: 0.5 }}>
                            {t("measures.references")}
                          </Typography>
                          {validationResult.referenced_measure_names.map((n) => (
                            <Typography key={n} component="span" variant="caption" sx={{ px: 0.5, py: 0.125, borderRadius: 0.5, border: "1px solid", borderColor: ui.green, color: ui.green, fontSize: 11 }}>{n}</Typography>
                          ))}
                        </Box>
                      )}
                    </Alert>
                  ) : (
                    <Alert severity="error" sx={{ py: 0 }}>
                      {validationResult.error ?? t("measures.invalidExpression")}
                    </Alert>
                  )}
                </Box>
              )}
              <FormControl fullWidth margin="dense">
                <InputLabel>{t("measures.aggregationMode")}</InputLabel>
                <Select inputProps={{ "aria-label": t("measures.aggregationMode") }}
                  value={measCalcMode}
                  label={t("measures.aggregationMode")}
                  onChange={(e) =>
                    setMeasCalcMode(
                      e.target.value as
                        | "expression_as_written"
                        | "per_row_then_aggregate",
                    )
                  }
                >
                  {CALC_AGG_MODES.map((m) => (
                    <MenuItem key={m.value} value={m.value}>
                      {t(m.label)}
                    </MenuItem>
                  ))}
                </Select>
              </FormControl>
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ display: "block", mb: 1 }}
              >
                {(() => {
                  const desc = CALC_AGG_MODES.find(
                    (m) => m.value === measCalcMode,
                  )?.description;
                  return desc ? t(desc) : "";
                })()}
              </Typography>
            </>
          )}

          <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.aggregation")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.aggregation") }}
              value={measAgg}
              label={t("measures.aggregation")}
              onChange={(e) =>
                setMeasAgg(e.target.value as MeasureCreate["default_agg"])
              }
            >
              {AGG_OPTIONS.map((a) => (
                <MenuItem key={a} value={a}>
                  {a}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          <TextField
            label={t("measures.dataType")}
            fullWidth
            margin="dense"
            value={measDataType}
            onChange={(e) => setMeasDataType(e.target.value)}
          />

          <MeasureFormatField
            value={measFormatChoice}
            onChange={setMeasFormat}
            emptyLabel={t("measures.formatNone")}
          />
          <ManagedInCatalogNote projectId={projectId} property="format" />

          {canSetSemiAdditive && (
            <>
              <Typography variant="subtitle2" sx={{ mt: 2, mb: 0.5 }}>
                {t("measures.additivity")}
              </Typography>
              <Typography variant="caption" color="text.secondary" display="block" mb={0.5}>
                {t("measures.additivityPreferenceInfo")}
              </Typography>
              <FormControlLabel
                control={
                  <Switch
                    checked={measAdditiveChoice ?? !editingMeasure?.non_additive_declared}
                    onChange={(e) => setMeasAdditiveChoice(e.target.checked)}
                  />
                }
                label={t("measures.allowAdditiveTotals")}
                sx={{ mt: 0.5 }}
              />
            </>
          )}

          {canSetSemiAdditive && <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.semiAdditiveBehavior")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.semiAdditiveBehavior") }}
              value={measSemiAdditive}
              label={t("measures.semiAdditiveBehavior")}
              onChange={(e) =>
                setMeasSemiAdditive(e.target.value as SemiAdditiveBehavior | "")
              }
            >
              <MenuItem value="">{t("semiAdditive.none")}</MenuItem>
              {SEMI_ADDITIVE_OPTIONS.map((opt) => (
                <MenuItem key={opt.value} value={opt.value}>
                  {t(opt.label)}
                </MenuItem>
              ))}
            </Select>
            <FormHelperText>
              {t("measures.semiAdditiveHelp")}
            </FormHelperText>
          </FormControl>}

          {measType !== "composite" && !isEditingVariant && (
            <DefaultDateDimensionField
              projectId={projectId!}
              modelId={modelId!}
              sourceTableId={measType === "calculated" ? "" : measTableId}
              sourceUdaId={
                measType !== "calculated" && selectedAttribute?.is_user_defined
                  ? measAttrId
                  : ""
              }
              value={{ columnId: measDateDimColId, udaId: measDateDimUdaId }}
              onChange={(next) => {
                setMeasDateDimColId(next.columnId);
                setMeasDateDimUdaId(next.udaId);
              }}
              required={!!measSemiAdditive}
            />
          )}

          {isEditingVariant && (() => {
            const base = measures.data?.find(
              (m) => m.id === editingMeasure?.variant_of_measure_id,
            );
            return (
              <InheritedDefaultDateField
                projectId={projectId!}
                modelId={modelId!}
                baseName={base?.display_name || base?.name || ""}
                baseSourceTableId={base?.source_table_id ?? ""}
                baseSourceUdaId={base?.user_defined_attribute_id ?? ""}
                value={{
                  columnId: base?.date_dimension_column_id ?? "",
                  udaId: base?.date_dimension_uda_id ?? "",
                }}
              />
            );
          })()}

          {(createMeas.isError || updateMeas.isError) && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(
                createMeas.error || updateMeas.error,
                t(editingMeasureId ? "measures.updateFailed" : "measures.createFailed"),
              )}
            </Alert>
          )}

          {/* Cross-model reference (same project only) */}
          <Box mt={2}>
            <Typography variant="subtitle2" gutterBottom>{t("measures.crossModelRef")}</Typography>
            <Typography variant="caption" color="text.secondary" display="block" mb={1}>
              {t("measures.crossModelRefInfo")}
            </Typography>
            <FormControl fullWidth margin="dense" size="small">
              <InputLabel>{t("measures.sourceModelLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("measures.sourceModelLabel") }}
                value={crossModelSourceModelId}
                label={t("measures.sourceModelLabel")}
                onChange={(e) => {
                  setCrossModelSourceModelId(e.target.value);
                  setCrossModelSourceMeasureId("");
                }}
              >
                <MenuItem value="">{t("common.none")}</MenuItem>
                {otherModels.map((m) => (
                  <MenuItem key={m.id} value={m.id}>
                    {m.display_name || m.slug}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <FormControl
              fullWidth
              margin="dense"
              size="small"
              disabled={!crossModelSourceModelId}
            >
              <InputLabel>{t("measures.sourceMeasureLabel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("measures.sourceMeasureLabel") }}
                value={crossModelSourceMeasureId}
                label={t("measures.sourceMeasureLabel")}
                onChange={(e) => setCrossModelSourceMeasureId(e.target.value)}
              >
                <MenuItem value="">{t("common.none")}</MenuItem>
                {crossModelMeasures.map((m) => (
                  <MenuItem key={m.id} value={m.id} disabled={availability.scoped} title={availability.scoped ? t("workingTarget.draft") : ""}>
                    {m.display_name || m.name}
                  </MenuItem>
                ))}
                {crossModelSourceModelId && crossModelMeasures.length === 0 && (
                  <MenuItem value="" disabled>
                    {projectModels.isLoading ? t("measures.loading") : t("measures.noMeasuresFound")}
                  </MenuItem>
                )}
              </Select>
            </FormControl>
          </Box>
          {(measType === "calculated" || measType === "composite") && (
            <Box sx={{ mt: 2 }}>
              {sampleValue !== undefined && (
                <Alert severity="info" sx={{ py: 0 }}>
                  {t("measures.sampleValue")}: <strong>{sampleValue || t("measures.sampleValueEmpty")}</strong>
                </Alert>
              )}
              {sampleError && (
                <Alert severity="warning" sx={{ py: 0 }}>
                  {sampleError}
                </Alert>
              )}
            </Box>
          )}
        </DialogContent>
        <DialogActions sx={{ flexDirection: "column", alignItems: "stretch", gap: 0.5, px: 3, pb: 2 }}>
          {(() => {
            const reasons: string[] = [];
            if (missingMeasureName) reasons.push(t("measures.nameRequired"));
            if (missingMeasureSource) reasons.push(t("measures.sourceRequired"));
            if (measType === "calculated" && !measExpression.trim())
              reasons.push(t("measures.expressionRequired"));
            if (measType === "composite" && !compositeProgramIsComplete(measComposite))
              reasons.push(t("measures.compositeIncomplete"));
            if (defaultDateMissing) reasons.push(t("measures.defaultDateRequired"));
            if (
              measType === "calculated" &&
              validationResult != null &&
              !validationResult.valid
            )
              reasons.push(t("measures.expressionValidationError"));
            if (reasons.length === 0) {
              return null;
            }
            return (
              <Typography variant="caption" color="error" sx={{ textAlign: "right" }}>
                {reasons.join(" ")}
              </Typography>
            );
          })()}
          <Box display="flex" justifyContent="flex-end" gap={1}>
            <Button onClick={() => setDialogOpen(false)}>{t("common.cancel")}</Button>
            {(measType === "calculated" || measType === "composite") && (
              <Button
                variant="outlined"
                onClick={() => void handleShowSample()}
                disabled={
                  sampleLoading ||
                  (measType === "calculated"
                    ? !measExpression.trim()
                    : !compositeProgramIsComplete(measComposite))
                }
              >
                {sampleLoading ? <CircularProgress size={18} /> : t("measures.sampleValueButton")}
              </Button>
            )}
            <Button
              variant="contained"
              onClick={() => (editingMeasureId ? void handleMeasureSave() : createMeas.mutate())}
              disabled={
                !availability.allows("measure", editingMeasureId) ||
                missingMeasureName ||
                missingMeasureSource ||
                invalidVariantWindow ||
                (typeof measFormatChoice !== "string" && !measFormat.trim()) ||
                createMeas.isPending ||
                updateMeas.isPending ||
                renameImpactLoading ||
                (measType === "composite" && !compositeProgramIsComplete(measComposite)) ||
                (measType === "calculated" &&
                  (!measExpression.trim() ||
                    validationLoading ||
                    (validationResult != null && !validationResult.valid)))
              }
            >
              {createMeas.isPending || updateMeas.isPending ? (
                <CircularProgress size={18} />
              ) : editingMeasureId ? t("common.save") : t("common.add")}
            </Button>
            {renameImpactError && (
              <Typography variant="caption" color="error">
                {renameImpactError}
              </Typography>
            )}
          </Box>
        </DialogActions>
      </Dialog>

      <MeasureRenameImpactDialog
        impact={renameImpact}
        open={Boolean(renameImpact)}
        onCancel={() => setRenameImpact(null)}
        onConfirm={() => {
          setRenameImpact(null);
          updateMeas.mutate();
        }}
      />

      <Dialog open={tvDialogOpen} onClose={() => setTvDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{t("measures.timeVariant.addTitle")}</DialogTitle>
        <DialogContent>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.baseMeasureLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.baseMeasureLabel") }}
              value={tvBaseMeasureId}
              label={t("measures.baseMeasureLabel")}
              onChange={(e) => {
                setTvBaseMeasureId(e.target.value);
                // F-015-23: eligibility is computed per base measure, so a kind
                // valid for the previous base may be ineligible for the new one.
                // Reset the kind selection (and its dependent fields) so the
                // picker re-evaluates against the newly fetched eligibility.
                setTvKind("");
                setTvN("");
                setTvName("");
                setTvDisplay("");
                setTvNameEdited(false);
                setTvDisplayEdited(false);
                setTvFormat("");
              }}
            >
              <MenuItem value="">{t("measures.selectBaseMeasure")}</MenuItem>
              {(measures.data ?? [])
                .filter((m) => !isTimeVariantMeasure(m) && !isCompositeMeasure(m) && !m.cross_model_source_model_id)
                .map((m) => (
                  <MenuItem key={m.id} value={m.id} disabled={!availability.allows("measure", m.id)}>
                    {m.name}
                    {m.display_name && m.display_name !== m.name ? ` (${m.display_name})` : ""}
                  </MenuItem>
                ))}
            </Select>
          </FormControl>
          <FormControl fullWidth margin="dense">
            <InputLabel>{t("measures.variantTypeLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("measures.variantTypeLabel") }}
              value={tvKind}
              label={t("measures.variantTypeLabel")}
              disabled={!tvBaseMeasureId || tvAvailableVariants.isFetching || tvAvailableVariants.isError}
              onChange={(e) => {
                const kind = e.target.value;
                setTvKind(kind);
                const base = (measures.data ?? []).find((m) => m.id === tvBaseMeasureId);
                if (base) {
                  if (!tvNameEdited) setTvName(`${base.name}_${kind}`);
                  if (!tvDisplayEdited) setTvDisplay(`${base.display_name || base.name} (${t(TIME_VARIANT_LABELS[kind] ?? kind)})`);
                }
                if (isParametricVariant(kind)) {
                  setTvN(TIME_VARIANT_DEFAULT_N[kind] ?? "");
                } else {
                  setTvN("");
                }
                // F-015-24: a ratio/percentage variant (yoy_growth_pct, …)
                // emits a decimal ratio, so default its format to percent
                // rather than inheriting the base measure's (e.g. currency).
                // Only set the default when the modeler has not chosen a
                // format yet; never override an explicit choice.
                setTvFormat((prev) =>
                  isRatioVariant(kind) && !prev
                    ? RATIO_VARIANT_DEFAULT_FORMAT
                    : prev,
                );
              }}
            >
              <MenuItem value="">{t("measures.selectVariant")}</MenuItem>
              {(tvAvailableVariants.data?.variants ?? []).map(({ kind, eligible, reason, existing_measure_id }) => {
                // Disable kinds the base measure cannot support or already
                // has, and append the service's reason inline.
                const exists = Boolean(existing_measure_id);
                const disabled = !eligible || exists;
                const suffix = exists
                  ? ` — ${t("variant.alreadyAdded")}`
                  : !eligible && reason
                    ? ` — ${reason}`
                    : "";
                return (
                  <MenuItem key={kind} value={kind} disabled={disabled}>
                    {t(TIME_VARIANT_LABELS[kind] ?? kind)}
                    {suffix}
                  </MenuItem>
                );
              })}
            </Select>
            {tvAvailableVariants.isError && (
              <FormHelperText error>
                {extractApiError(tvAvailableVariants.error, t("errors.requestFailed"))}
              </FormHelperText>
            )}
          </FormControl>
          {isParametricVariant(tvKind) && (
            <TextField
              label={t("measures.nLabel")}
              fullWidth
              margin="dense"
              type="number"
              value={tvN}
              onChange={(e) => setTvN(e.target.value ? Number(e.target.value) : "")}
              inputProps={{ min: 1, max: 1000, step: 1 }}
              error={invalidWindowSize}
              helperText={invalidWindowSize ? t("measures.variantWindowSizeRequired") : undefined}
              placeholder={String(TIME_VARIANT_DEFAULT_N[tvKind] ?? "")}
            />
          )}
          {tvBaseMeasureId && tvKind && (
            <>
              <TextField
                label={t("measures.nameLabel")}
                fullWidth
                margin="normal"
                value={tvName}
                onChange={(e) => {
                  setTvName(e.target.value);
                  setTvNameEdited(true);
                }}
                helperText={t("measures.nameAutoHelp")}
              />
              <TextField
                label={t("common.displayName")}
                fullWidth
                margin="normal"
                value={tvDisplay}
                onChange={(e) => {
                  setTvDisplay(e.target.value);
                  setTvDisplayEdited(true);
                }}
              />
              <TextField
                label={t("measures.descriptionLabel")}
                fullWidth
                margin="normal"
                multiline
                minRows={2}
                maxRows={4}
                value={tvDescription}
                onChange={(e) => setTvDescription(e.target.value)}
              />
              <TextField
                label={t("measures.displayFolder")}
                fullWidth
                margin="normal"
                value={tvFolder}
                onChange={(e) => setTvFolder(e.target.value)}
              />
              <MeasureFormatField
                value={tvFormatChoice}
                onChange={setTvFormat}
                emptyLabel={t("measures.inheritFormat")}
              />
            </>
          )}
          {createTv.isError && (
            <Alert severity="error" sx={{ mt: 1 }}>
              {extractApiError(createTv.error, t("measures.createVariantFailed"))}
            </Alert>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setTvDialogOpen(false)}>{t("common.cancel")}</Button>
          <Button
            variant="contained"
            onClick={() => createTv.mutate()}
            disabled={availability.scoped || !tvBaseMeasureId || !tvKind || !tvName.trim() || invalidWindowSize || createTv.isPending ||
              (typeof tvFormatChoice !== "string" && !tvFormat.trim())}
          >
            {createTv.isPending ? <CircularProgress size={18} /> : t("common.add")}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
