import { Box, FormControl, IconButton, InputLabel, MenuItem, Select, Stack, TextField, Typography, Button } from "@mui/material";
import DeleteIcon from "@mui/icons-material/Delete";
import AddIcon from "@mui/icons-material/Add";
import { useT } from "../../i18n";
import { parseExactDecimal } from "../../utils/exactDecimal";

// A combine expression as a typed semantic tree (Bug-5346), carried as data and
// never as a formula string: a constant, a reference to a step's measure, or an
// operation over child nodes. The composite measure editor (Lane 4) presents
// each operand as one step.
export type ExprNode =
  | { const: number | string | boolean }
  | { ref: { step: string; measure: string } }
  | { op: string; args: ExprNode[] };

export type RecipeStep = {
  name: string;
  measures: string[];
};

export function isCompleteCompositeConstant(value: number | string | boolean): boolean {
  if (typeof value === "string") return value === value.trim() && parseExactDecimal(value) !== null;
  return typeof value === "number" && Number.isFinite(value);
}

// Bug-5346 — the combine expression is built as a typed semantic tree of data,
// never typed as a formula string. Each node is a constant, a reference to a
// step's measure, or an operation over child nodes. Step/measure names are
// chosen from the steps the user already defined, so they are pure data and can
// never collide with any grammar's reserved words.

type OpMeta = { min: number; max: number | null; label: string };

// Mirrors the backend _OP_ARITY table (src/recipes/eval.py).
const OPS: Record<string, OpMeta> = {
  add: { min: 2, max: 2, label: "+ (add)" },
  sub: { min: 2, max: 2, label: "− (subtract)" },
  mul: { min: 2, max: 2, label: "× (multiply)" },
  div: { min: 2, max: 2, label: "÷ (divide)" },
  floordiv: { min: 2, max: 2, label: "// (floor divide)" },
  mod: { min: 2, max: 2, label: "% (modulo)" },
  pow: { min: 2, max: 2, label: "^ (power)" },
  eq: { min: 2, max: 2, label: "= (equals)" },
  ne: { min: 2, max: 2, label: "≠ (not equals)" },
  lt: { min: 2, max: 2, label: "< (less than)" },
  le: { min: 2, max: 2, label: "≤ (less or equal)" },
  gt: { min: 2, max: 2, label: "> (greater than)" },
  ge: { min: 2, max: 2, label: "≥ (greater or equal)" },
  and: { min: 2, max: null, label: "and" },
  or: { min: 2, max: null, label: "or" },
  not: { min: 1, max: 1, label: "not" },
  neg: { min: 1, max: 1, label: "negate" },
  round: { min: 1, max: 2, label: "round()" },
  min: { min: 1, max: null, label: "min()" },
  max: { min: 1, max: null, label: "max()" },
  sum: { min: 1, max: null, label: "sum()" },
  abs: { min: 1, max: 1, label: "abs()" },
  len: { min: 1, max: 1, label: "len()" },
  if: { min: 3, max: 3, label: "if / else" },
};

type Kind = "none" | "const" | "ref" | "op";
type CompositeNodeType = "number" | "condition" | "precision";

const CONDITION_OPERATORS = new Set(["eq", "ne", "lt", "le", "gt", "ge", "and", "or", "not"]);
const NUMERIC_OPERATORS = new Set(["add", "sub", "mul", "div", "min", "max", "sum", "abs", "neg", "round", "if"]);

function compositeChildType(op: string, index: number): CompositeNodeType {
  if (op === "round" && index === 1) return "precision";
  if (op === "and" || op === "or" || op === "not" || (op === "if" && index === 0)) {
    return "condition";
  }
  return "number";
}

function kindOf(node: ExprNode | null): Kind {
  if (node == null) return "none";
  if ("const" in node) return "const";
  if ("ref" in node) return "ref";
  return "op";
}

function defaultNodeForKind(kind: Kind, steps: RecipeStep[]): ExprNode | null {
  if (kind === "none") return null;
  if (kind === "const") return { const: 0 };
  if (kind === "ref") {
    const step = steps[0];
    return { ref: { step: step?.name ?? "", measure: step?.measures[0] ?? "" } };
  }
  return { op: "div", args: [defaultNodeForKind("ref", steps)!, defaultNodeForKind("ref", steps)!] };
}

function defaultArgument(steps: RecipeStep[], type?: CompositeNodeType): ExprNode {
  if (type === "precision") return { const: 0 };
  const ref = defaultNodeForKind("ref", steps)!;
  if (type === "condition") return { op: "eq", args: [ref, { const: 0 }] };
  return ref;
}

function NodeEditor({
  node,
  steps,
  onChange,
  depth = 0,
  allowNone = false,
  compositeType,
}: {
  node: ExprNode | null;
  steps: RecipeStep[];
  onChange: (next: ExprNode | null) => void;
  depth?: number;
  allowNone?: boolean;
  compositeType?: CompositeNodeType;
}) {
  const t = useT();
  const kind = kindOf(node);
  const opNode = node && "op" in node ? node : null;
  const opMeta = opNode ? OPS[opNode.op] : undefined;
  const childType = (op: string, index: number) => compositeType && compositeChildType(op, index);
  const compositeOperators = compositeType === "condition" ? CONDITION_OPERATORS : NUMERIC_OPERATORS;
  const operatorChoices = Object.entries(OPS).filter(([op]) => !compositeType || compositeOperators.has(op));
  const invalidConstant = Boolean(compositeType && node && "const" in node
    && node.const !== "" && !isCompleteCompositeConstant(node.const));

  return (
    <Box
      sx={{
        borderLeft: depth > 0 ? 2 : 0,
        borderColor: "divider",
        pl: depth > 0 ? 1.5 : 0,
        py: 0.5,
      }}
    >
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
        <FormControl size="small" sx={{ minWidth: 130 }}>
          <InputLabel>{t("recipes.combineNodeKind")}</InputLabel>
          <Select inputProps={{ "aria-label": t("recipes.combineNodeKind") }}
            label={t("recipes.combineNodeKind")}
            value={kind}
            onChange={(e) => onChange(e.target.value === "op" && compositeType === "condition"
              ? defaultArgument(steps, compositeType)
              : defaultNodeForKind(e.target.value as Kind, steps))}
          >
            {allowNone && <MenuItem value="none">{t("recipes.combineKindNone")}</MenuItem>}
            {(compositeType !== "precision" || kind === "op") &&
              <MenuItem value="op" disabled={compositeType === "precision"}>{t("recipes.combineKindOp")}</MenuItem>}
            {(!compositeType || compositeType === "number" || kind === "ref") &&
              <MenuItem value="ref" disabled={compositeType === "condition" || compositeType === "precision"}>
                {t("recipes.combineKindRef")}
              </MenuItem>}
            {(compositeType !== "condition" || kind === "const") &&
              <MenuItem value="const" disabled={compositeType === "condition"}>{t("recipes.combineKindConst")}</MenuItem>}
          </Select>
        </FormControl>

        {kind === "const" && node && "const" in node && (
          <TextField
            label={t("recipes.combineConstValue")}
            size="small"
            type={compositeType ? "text" : "number"}
            inputProps={compositeType ? { inputMode: "decimal" } : undefined}
            value={String(node.const)}
            onChange={(e) => onChange({ const: compositeType ? e.target.value : Number(e.target.value) })}
            error={invalidConstant}
            helperText={invalidConstant ? t("recipes.combineConstInvalid") : undefined}
            sx={{ width: 140 }}
          />
        )}

        {kind === "ref" && node && "ref" in node && (
          <RefEditor node={node} steps={steps} onChange={onChange} />
        )}

        {opNode && compositeType !== "precision" && (
          <FormControl size="small" sx={{ minWidth: 160 }}>
            <InputLabel>{t("recipes.combineOperation")}</InputLabel>
            <Select inputProps={{ "aria-label": t("recipes.combineOperation") }}
              label={t("recipes.combineOperation")}
              value={opNode.op}
              onChange={(e) => {
                const op = String(e.target.value);
                const meta = OPS[op];
                const args = opNode.args.map((arg, i) => childType(op, i) === childType(opNode.op, i)
                  ? arg
                  : defaultArgument(steps, childType(op, i)));
                while (args.length < meta.min) args.push(defaultArgument(steps, childType(op, args.length)));
                if (meta.max != null && args.length > meta.max) args.length = meta.max;
                onChange({ op, args });
              }}
            >
              {!operatorChoices.some(([op]) => op === opNode.op) && (
                <MenuItem value={opNode.op} disabled>{opMeta?.label ?? opNode.op}</MenuItem>
              )}
              {operatorChoices.map(([op, meta]) => (
                <MenuItem key={op} value={op}>
                  {meta.label}
                </MenuItem>
              ))}
            </Select>
          </FormControl>
        )}
      </Stack>

      {opNode && compositeType !== "precision" && (
        <Box sx={{ mt: 0.5 }}>
          {opNode.args.map((arg, i) => {
            const canRemove = opMeta && opNode.args.length > opMeta.min &&
              (opNode.op !== "round" || i === 1);
            return (
              <Stack key={i} direction="row" spacing={0.5} alignItems="flex-start">
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <NodeEditor
                    node={arg}
                    steps={steps}
                    depth={depth + 1}
                    compositeType={childType(opNode.op, i)}
                    onChange={(next) => {
                      const args = [...opNode.args];
                      args[i] = next ?? { const: 0 };
                      onChange({ ...opNode, args });
                    }}
                  />
                </Box>
                {canRemove && (
                  <IconButton
                    size="small"
                    onClick={() => onChange({ ...opNode, args: opNode.args.filter((_, j) => j !== i) })}
                  >
                    <DeleteIcon fontSize="small" />
                  </IconButton>
                )}
              </Stack>
            );
          })}
          {opMeta && (opMeta.max == null ||
            (compositeType && opNode.op === "round" && opNode.args.length === 1)) && (
            <Button
              size="small"
              startIcon={<AddIcon />}
              onClick={() => onChange({
                ...opNode,
                args: [...opNode.args, defaultArgument(steps, childType(opNode.op, opNode.args.length))],
              })}
            >
              {t("recipes.combineAddArgument")}
            </Button>
          )}
        </Box>
      )}
    </Box>
  );
}

function RefEditor({
  node,
  steps,
  onChange,
}: {
  node: { ref: { step: string; measure: string } };
  steps: RecipeStep[];
  onChange: (next: ExprNode) => void;
}) {
  const t = useT();
  const step = steps.find((s) => s.name === node.ref.step);
  return (
    <>
      <FormControl size="small" sx={{ minWidth: 140 }}>
        <InputLabel>{t("recipes.combineRefStep")}</InputLabel>
        <Select inputProps={{ "aria-label": t("recipes.combineRefStep") }}
          label={t("recipes.combineRefStep")}
          value={steps.some((s) => s.name === node.ref.step) ? node.ref.step : ""}
          onChange={(e) => {
            const stepName = String(e.target.value);
            const m = steps.find((s) => s.name === stepName)?.measures[0] ?? "";
            onChange({ ref: { step: stepName, measure: m } });
          }}
        >
          {steps.map((s, i) => (
            <MenuItem key={i} value={s.name}>
              {s.name || `(step ${i + 1})`}
            </MenuItem>
          ))}
        </Select>
      </FormControl>
      <FormControl size="small" sx={{ minWidth: 140 }}>
        <InputLabel>{t("recipes.combineRefMeasure")}</InputLabel>
        <Select inputProps={{ "aria-label": t("recipes.combineRefMeasure") }}
          label={t("recipes.combineRefMeasure")}
          value={step?.measures.includes(node.ref.measure) ? node.ref.measure : ""}
          onChange={(e) => onChange({ ref: { step: node.ref.step, measure: String(e.target.value) } })}
        >
          {(step?.measures ?? []).map((m, i) => (
            <MenuItem key={i} value={m}>
              {m}
            </MenuItem>
          ))}
        </Select>
      </FormControl>
    </>
  );
}

export default function CombineExpressionBuilder({
  value,
  steps,
  onChange,
  composite = false,
}: {
  value: ExprNode | null;
  steps: RecipeStep[];
  onChange: (next: ExprNode | null) => void;
  composite?: boolean;
}) {
  const t = useT();
  return (
    <Box sx={{ border: 1, borderColor: "divider", p: 1.5, borderRadius: 1 }}>
      <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
        {t("recipes.combineLabel")}
      </Typography>
      <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 1 }}>
        {t("recipes.combineExpressionHelp")}
      </Typography>
      <NodeEditor node={value} steps={steps} onChange={onChange}
        compositeType={composite ? "number" : undefined} allowNone={!composite} />
    </Box>
  );
}
