// Composite measure definition (revival plan Lane 4): operands (a measure from any
// model of the project) and a typed combine expression over them. The expression
// editor is the existing CombineExpressionBuilder; each operand is presented to it
// as one "step" whose single measure is the operand's measure, and references are
// translated to {operand_id, measure_id} on the way out.
import { useMemo } from "react";
import { useQueries } from "@tanstack/react-query";
import { Box, Button, FormControl, IconButton, InputLabel, MenuItem, Select, Stack, Typography } from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";

import { factGroupsApi, measuresApi } from "../../api/client";
import { useModels } from "../../api/hooks";
import type { CompositeExprNode, CompositeOperand, CompositeProgram, FactGroup, Measure } from "../../api/types";
import { useT } from "../../i18n";
import CombineExpressionBuilder, {
  isCompleteCompositeConstant, type ExprNode, type RecipeStep,
} from "../Settings/CombineExpressionBuilder";
import { isCompositeMeasure } from "@tessallite/shared-ui/utils/measureKind";

interface Props {
  projectId: string;
  homeModelId: string;
  value: CompositeProgram | null;
  onChange: (next: CompositeProgram) => void;
}

function newOperand(modelId: string): CompositeOperand {
  return { id: crypto.randomUUID(), model_id: modelId, measure_id: "" };
}

const UNSET_EXPRESSION: CompositeExprNode = { ref: { operand_id: "", measure_id: "" } };

// Each operand carries exactly one measure, shown to the builder by name; the
// operand (not the displayed name) decides the reference on the way out.
function toBuilder(
  node: CompositeExprNode, labelOf: Map<string, string>, nameOf: Map<string, string>,
): ExprNode {
  if ("const" in node) return node;
  if ("ref" in node) {
    return { ref: { step: labelOf.get(node.ref.operand_id) ?? "", measure: nameOf.get(node.ref.operand_id) ?? "" } };
  }
  return { op: node.op, args: node.args.map((arg) => toBuilder(arg, labelOf, nameOf)) };
}

function fromBuilder(node: ExprNode | null, operandOf: Map<string, CompositeOperand>): CompositeExprNode {
  if (node == null) return UNSET_EXPRESSION;
  if ("const" in node) return node;
  if ("ref" in node) {
    const operand = operandOf.get(node.ref.step);
    return { ref: { operand_id: operand?.id ?? "", measure_id: operand?.measure_id ?? "" } };
  }
  return { op: node.op, args: node.args.map((arg) => fromBuilder(arg, operandOf)) };
}

// Point every reference to an operand at that operand's current measure, so the
// saved expression always names the measure the editor shows (T20-R1-08).
export function retargetReferences(node: CompositeExprNode, operandId: string, measureId: string): CompositeExprNode {
  if ("const" in node) return node;
  if ("ref" in node) {
    return node.ref.operand_id === operandId ? { ref: { operand_id: operandId, measure_id: measureId } } : node;
  }
  return { op: node.op, args: node.args.map((arg) => retargetReferences(arg, operandId, measureId)) };
}

// Change one operand. A new model or measure clears its fact group, which belonged
// to the previous choice, and the expression follows the new measure.
export function updateOperand(
  program: CompositeProgram, operandId: string, patch: Partial<Omit<CompositeOperand, "id">>,
): CompositeProgram {
  const target = program.operands.find((o) => o.id === operandId);
  if (!target) return program;
  const changesMeasure = ("model_id" in patch && patch.model_id !== target.model_id)
    || ("measure_id" in patch && patch.measure_id !== target.measure_id);
  const next: CompositeOperand = { ...target, ...patch };
  if (changesMeasure && !("fact_group_id" in patch)) next.fact_group_id = null;
  return {
    operands: program.operands.map((o) => (o.id === operandId ? next : o)),
    combine: retargetReferences(program.combine, operandId, next.measure_id),
  };
}

export function compositeProgramIsComplete(value: CompositeProgram | null): boolean {
  if (!value?.combine || value.operands.length === 0) return false;
  if (value.operands.some((o) => !o.model_id || !o.measure_id)) return false;
  const measureOf = new Map(value.operands.map((o) => [o.id, o.measure_id]));
  const expressionComplete = (node: CompositeExprNode): boolean => {
    if ("const" in node) return isCompleteCompositeConstant(node.const);
    if ("ref" in node) return measureOf.get(node.ref.operand_id) === node.ref.measure_id;
    return node.args.every(expressionComplete);
  };
  return expressionComplete(value.combine);
}

export default function CompositeMeasureFields({ projectId, homeModelId, value, onChange }: Props) {
  const t = useT();
  const models = useModels(projectId);
  // Bug-10531: the starting operand keeps one id across renders; a fresh id on
  // every render remounted its selectors and lost the reference target.
  const emptyProgram = useMemo<CompositeProgram>(
    () => ({ operands: [newOperand(homeModelId)], combine: UNSET_EXPRESSION }),
    [homeModelId],
  );
  const program: CompositeProgram = value ?? emptyProgram;
  const modelIds = [...new Set(program.operands.map((o) => o.model_id).filter(Boolean))];
  const measureQueries = useQueries({
    queries: modelIds.map((modelId) => ({
      queryKey: ["measures", projectId, modelId],
      queryFn: ({ signal }: { signal?: AbortSignal }) => measuresApi.list(projectId, modelId, signal),
      enabled: !!projectId && !!modelId,
    })),
  });
  const measuresByModel = useMemo(() => {
    const out = new Map<string, Measure[]>();
    modelIds.forEach((modelId, index) => {
      out.set(modelId, ((measureQueries[index]?.data ?? []) as Measure[]).filter((m) => !isCompositeMeasure(m)));
    });
    return out;
  }, [modelIds.join(","), measureQueries.map((q) => q.dataUpdatedAt).join(",")]);
  const groupQueries = useQueries({
    queries: modelIds.map((modelId) => ({
      queryKey: ["factGroups", projectId, modelId],
      queryFn: ({ signal }: { signal?: AbortSignal }) => factGroupsApi.list(projectId, modelId, signal),
      enabled: !!projectId && !!modelId,
    })),
  });
  const groupsOf = (modelId: string) =>
    ((groupQueries[modelIds.indexOf(modelId)]?.data ?? []) as FactGroup[]);
  const modelName = (id: string) => (models.data ?? []).find((m) => m.id === id)?.display_name ?? id.slice(0, 8);
  const measureName = (operand: CompositeOperand) =>
    measuresByModel.get(operand.model_id)?.find((m) => m.id === operand.measure_id)?.name ?? "";

  const labelOf = new Map(program.operands.map((o, i) => [o.id, `${i + 1}. ${modelName(o.model_id)}: ${measureName(o) || "?"}`]));
  const operandOf = new Map(program.operands.map((o) => [labelOf.get(o.id) ?? o.id, o]));
  const nameOf = new Map(program.operands.map((o) => [o.id, measureName(o) || "?"]));
  const steps: RecipeStep[] = program.operands.map((o) => ({
    name: labelOf.get(o.id) ?? o.id,
    measures: o.measure_id ? [nameOf.get(o.id) ?? "?"] : [],
  }));

  function setOperands(operands: CompositeOperand[]) {
    onChange({ ...program, operands });
  }

  return (
    <Box sx={{ mt: 1 }} data-testid="composite-measure-fields">
      <Typography variant="subtitle2">{t("measures.compositeOperands")}</Typography>
      <Typography variant="caption" color="text.secondary" display="block" mb={1}>
        {t("measures.compositeHelp")}
      </Typography>
      <Stack spacing={1}>
        {program.operands.map((operand, index) => (
          <Stack key={operand.id} direction="row" spacing={1} alignItems="center">
            <Typography variant="body2" sx={{ minWidth: 20 }}>{index + 1}.</Typography>
            <FormControl size="small" sx={{ minWidth: 180 }}>
              <InputLabel>{t("measures.compositeModel")}</InputLabel>
              <Select inputProps={{ "aria-label": t("measures.compositeModel") }}
                label={t("measures.compositeModel")}
                value={operand.model_id}
                onChange={(e) => onChange(updateOperand(program, operand.id, { model_id: String(e.target.value), measure_id: "" }))}
              >
                {(models.data ?? []).map((m) => (
                  <MenuItem key={m.id} value={m.id}>{m.display_name ?? m.slug}</MenuItem>
                ))}
              </Select>
            </FormControl>
            <FormControl size="small" sx={{ minWidth: 180 }}>
              <InputLabel>{t("measures.compositeMeasure")}</InputLabel>
              <Select inputProps={{ "aria-label": t("measures.compositeMeasure") }}
                label={t("measures.compositeMeasure")}
                value={operand.measure_id}
                onChange={(e) => onChange(updateOperand(program, operand.id, { measure_id: String(e.target.value) }))}
              >
                {(measuresByModel.get(operand.model_id) ?? []).map((m) => (
                  <MenuItem key={m.id} value={m.id}>{m.display_name || m.name}</MenuItem>
                ))}
              </Select>
            </FormControl>
            <FormControl size="small" sx={{ minWidth: 160 }}>
              <InputLabel>{t("measures.compositeFactGroup")}</InputLabel>
              <Select inputProps={{ "aria-label": t("measures.compositeFactGroup") }}
                label={t("measures.compositeFactGroup")}
                value={operand.fact_group_id ?? ""}
                displayEmpty
                onChange={(e) => onChange(updateOperand(program, operand.id, { fact_group_id: String(e.target.value) || null }))}
              >
                <MenuItem value="">{t("measures.compositeFactGroupAuto")}</MenuItem>
                {groupsOf(operand.model_id).map((g) => (
                  <MenuItem key={g.id} value={g.id}>{g.name}</MenuItem>
                ))}
              </Select>
            </FormControl>
            {program.operands.length > 1 && (
              <IconButton
                size="small"
                aria-label={t("measures.compositeRemoveOperand")}
                onClick={() => setOperands(program.operands.filter((o) => o.id !== operand.id))}
              >
                <DeleteIcon fontSize="small" />
              </IconButton>
            )}
          </Stack>
        ))}
      </Stack>
      <Button size="small" startIcon={<AddIcon />} sx={{ mt: 1, mb: 1 }}
        onClick={() => setOperands([...program.operands, newOperand(homeModelId)])}>
        {t("measures.compositeAddOperand")}
      </Button>
      <CombineExpressionBuilder
        composite
        value={toBuilder(program.combine ?? UNSET_EXPRESSION, labelOf, nameOf)}
        steps={steps}
        onChange={(next) => onChange({ ...program, combine: fromBuilder(next, operandOf) })}
      />
    </Box>
  );
}
