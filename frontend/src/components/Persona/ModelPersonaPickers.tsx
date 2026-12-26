/**
 * Bug-10508: per-model persona choice for a query that spans several models.
 *
 * A composite measure's operands can come from other models in the project.
 * The query router resolves each operand under the caller's persona for THAT
 * model (`ExecuteRequest.model_personas`, Bug-10452); a user with several
 * personas on an operand's model must choose one. The model service already
 * returns each composite's operand models (`Measure.composite_program`), so
 * this module only reads that metadata — the router validates every choice.
 */
import { Box, Stack, Typography } from "@mui/material";
import { useModels } from "../../api/hooks";
import type { Measure } from "../../api/types";
import { useT } from "../../i18n";
import PersonaPicker from "./PersonaPicker";

/** Models, other than the home model, that the given measures' composite
 * operands read. Empty for a single-model query. */
export function foreignOperandModelIds(
  measures: readonly Pick<Measure, "composite_program">[],
  homeModelId: string,
): string[] {
  const home = homeModelId.toLowerCase();
  const ids = new Set<string>();
  for (const measure of measures) {
    for (const operand of measure.composite_program?.operands ?? []) {
      if (operand.model_id && operand.model_id.toLowerCase() !== home) ids.add(operand.model_id);
    }
  }
  return [...ids].sort();
}

/** Home-model measures a SQL text names. A name lookup of the model's own
 * measure names (unquoted words, double-quoted and bracket-quoted identifiers, outside string
 * literals and comments) — not a parser; the router binds the query. */
export function measuresNamedInSql<M extends Pick<Measure, "name">>(
  sql: string,
  measures: readonly M[],
): M[] {
  const names = new Set<string>();
  const re = /'(?:[^']|'')*'|--[^\n]*|\/\*[\s\S]*?\*\/|"((?:[^"]|"")*)"|\[((?:[^\]]|\]\])*)\]|([A-Za-z_][A-Za-z0-9_$]*)/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(sql)) !== null) {
    const name = match[1]?.replace(/""/g, '"') ?? match[2]?.replace(/\]\]/g, "]") ?? match[3];
    if (name) names.add(name.toLowerCase());
  }
  return measures.filter((m) => names.has(m.name.toLowerCase()));
}

/** The choices that apply to the query's current foreign models, in the
 * `/execute` `model_personas` shape; undefined when there are none. */
export function modelPersonasFor(
  choices: Record<string, string>,
  modelIds: readonly string[],
): Record<string, string> | undefined {
  const out: Record<string, string> = {};
  for (const id of modelIds) if (choices[id]) out[id] = choices[id];
  return Object.keys(out).length > 0 ? out : undefined;
}

type Props = {
  projectId: string;
  modelIds: readonly string[];
  value: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
  factGroupValue?: Record<string, string>;
  onFactGroupChange?: (next: Record<string, string>) => void;
  principalKey?: string | null;
  disabled?: boolean;
  helpKey?: string;
};

/** Renders nothing for a single-model query, so that panel is unchanged. */
export default function ModelPersonaPickers(props: Props) {
  return props.modelIds.length > 0 ? <Pickers {...props} /> : null;
}

function Pickers({ projectId, modelIds, value, onChange, factGroupValue = {}, onFactGroupChange, principalKey, disabled,
  helpKey = "persona.multiModelHelp" }: Props) {
  const t = useT();
  const models = useModels(projectId);
  const nameOf = (id: string) => {
    const model = models.data?.find((m) => m.id === id);
    return model?.display_name || model?.slug || id;
  };
  return (
    <Box data-testid="model-persona-pickers">
      <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 0.5 }}>
        {t(helpKey)}
      </Typography>
      <Stack direction="row" gap={1} flexWrap="wrap">
        {modelIds.map((id) => (
          <PersonaPicker
            key={id}
            projectId={projectId}
            modelId={id}
            label={t("persona.modelLabel", { model: nameOf(id) })}
            value={value[id] ?? null}
            factGroupValue={factGroupValue[id] ?? null}
            factGroupLabel={t("persona.modelFactGroupLabel", { model: nameOf(id) })}
            principalKey={principalKey}
            disabled={disabled}
            onFactGroupChange={onFactGroupChange ? (groupId) => {
              const next = { ...factGroupValue };
              if (groupId) next[id] = groupId;
              else delete next[id];
              onFactGroupChange(next);
            } : undefined}
            onChange={(personaId) => {
              const next = { ...value };
              if (personaId) next[id] = personaId;
              else delete next[id];
              onChange(next);
            }}
          />
        ))}
      </Stack>
    </Box>
  );
}
