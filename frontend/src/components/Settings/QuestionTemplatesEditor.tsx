import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  FormControl,
  InputLabel,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { useConfirm } from "../Confirm";
import type { ShapeDocument } from "./shapesForm";
import {
  addTemplate,
  listTemplates,
  patchTemplate,
  recipeOf,
  removeTemplate,
  setOptional,
  setRecipe,
  splitCommas,
  splitLines,
  templateProblems,
  withBuiltinTemplates,
  type QuestionRecipe,
} from "./questionTemplates";

type Props = {
  doc: ShapeDocument | null;
  builtin: ShapeDocument | null;
  disabled: boolean;
  onChange: (next: ShapeDocument) => void;
};

/** Modeller editor for question templates: how the agent recognises a
 * question type, how the planner answers it and how the narrator presents it. */
export default function QuestionTemplatesEditor({ doc: rawDoc, builtin, disabled, onChange }: Props) {
  const t = useT();
  const confirm = useConfirm();
  const doc = rawDoc ? withBuiltinTemplates(rawDoc, builtin) : null;
  const templates = listTemplates(doc);
  const [selected, setSelected] = useState("");
  const [newId, setNewId] = useState("");
  const [addError, setAddError] = useState<string | null>(null);
  // Bug-10505: the raw text of the list fields while they are being edited.
  // The parsed list is stored on every keystroke, but the field keeps showing
  // what was typed (trailing spaces, empty new lines, a trailing comma) until
  // it loses focus.
  const [examplesDraft, setExamplesDraft] = useState<string | null>(null);
  const [slotsDraft, setSlotsDraft] = useState<string | null>(null);

  useEffect(() => {
    setExamplesDraft(null);
    setSlotsDraft(null);
  }, [selected]);

  useEffect(() => {
    if (!templates.some((item) => item.id === selected)) setSelected(templates[0]?.id ?? "");
  }, [templates, selected]);

  const current = templates.find((item) => item.id === selected);
  const patch = (updater: Parameters<typeof patchTemplate>[2]) => {
    if (doc && current && !disabled) onChange(patchTemplate(doc, current.id, updater));
  };

  function add() {
    if (!doc) return;
    const result = addTemplate(doc, selected, newId);
    if (!result.ok) {
      setAddError(result.error === "duplicate" ? t("agent.templates.idTaken") : t("agent.templates.idInvalid"));
      return;
    }
    setAddError(null);
    setNewId("");
    setSelected(result.id);
    onChange(result.doc);
  }

  async function remove() {
    if (!doc || !current) return;
    const ok = await confirm({
      title: t("agent.templates.removeTitle"),
      message: t("agent.templates.removeMessage", { id: current.id }),
      confirmLabel: t("agent.templates.remove"),
      destructive: true,
    });
    if (ok) onChange(removeTemplate(doc, current.id));
  }

  const problems = current ? templateProblems(current) : [];

  return (
    <Stack spacing={1.5} data-testid="question-templates">
      <Typography variant="subtitle2">{t("agent.templates.title")}</Typography>
      <Typography variant="caption" color="text.secondary">{t("agent.templates.help")}</Typography>
      {templates.length === 0 ? (
        <Alert severity="info">{t("agent.templates.none")}</Alert>
      ) : (
        <FormControl size="small" sx={{ maxWidth: 420 }}>
          <InputLabel id="question-template-label">{t("agent.templates.template")}</InputLabel>
          <Select
            labelId="question-template-label"
            label={t("agent.templates.template")}
            value={selected}
            onChange={(e) => setSelected(String(e.target.value))}
          >
            {templates.map((item) => (
              <MenuItem key={item.id} value={item.id}>
                {item.description ? `${item.description} (${item.id})` : item.id}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      )}
      {current && (
        <Box sx={{ display: "grid", gap: 1.5 }}>
          <TextField
            label={t("agent.templates.description")}
            value={current.description ?? ""}
            onChange={(e) => patch((item) => ({ ...item, description: e.target.value }))}
            disabled={disabled}
            size="small"
          />
          <TextField
            label={t("agent.templates.examples")}
            helperText={t("agent.templates.examplesHelp")}
            value={examplesDraft ?? (current.examples ?? []).join("\n")}
            onChange={(e) => {
              setExamplesDraft(e.target.value);
              patch((item) => ({ ...item, examples: splitLines(e.target.value) }));
            }}
            onBlur={() => setExamplesDraft(null)}
            disabled={disabled}
            multiline
            minRows={2}
            size="small"
          />
          <TextField
            label={t("agent.templates.slots")}
            helperText={t("agent.templates.slotsHelp")}
            value={slotsDraft ?? (current.required_slots ?? []).join(", ")}
            onChange={(e) => {
              setSlotsDraft(e.target.value);
              patch((item) => ({ ...item, required_slots: splitCommas(e.target.value) }));
            }}
            onBlur={() => setSlotsDraft(null)}
            disabled={disabled}
            size="small"
          />
          <FormControl size="small" sx={{ maxWidth: 320 }}>
            <InputLabel id="question-template-recipe">{t("agent.templates.answeredBy")}</InputLabel>
            <Select
              labelId="question-template-recipe"
              label={t("agent.templates.answeredBy")}
              value={recipeOf(current)}
              onChange={(e) => patch((item) => setRecipe(item, e.target.value as QuestionRecipe))}
              disabled={disabled}
            >
              <MenuItem value="query">{t("agent.templates.recipeQuery")}</MenuItem>
              <MenuItem value="kpi">{t("agent.templates.recipeKpi")}</MenuItem>
              <MenuItem value="definition">{t("agent.templates.recipeDefinition")}</MenuItem>
            </Select>
          </FormControl>
          <TextField
            label={t("agent.templates.plannerInstructions")}
            helperText={t("agent.templates.plannerHelp")}
            value={current.planner_instructions ?? ""}
            onChange={(e) => patch((item) => setOptional(item, "planner_instructions", e.target.value))}
            disabled={disabled}
            multiline
            minRows={2}
            size="small"
          />
          <TextField
            label={t("agent.templates.narrationInstructions")}
            helperText={t("agent.templates.narrationHelp")}
            value={current.narration_instructions ?? ""}
            onChange={(e) => patch((item) => setOptional(item, "narration_instructions", e.target.value))}
            disabled={disabled}
            multiline
            minRows={2}
            size="small"
          />
          {problems.length > 0 && !disabled && (
            <Alert severity="warning">{t("agent.templates.incomplete")}</Alert>
          )}
          <Typography variant="caption" color="text.secondary" sx={{ fontFamily: "monospace" }}>
            {current.id}
          </Typography>
        </Box>
      )}
      {!disabled && (
        <Stack direction="row" spacing={1} alignItems="flex-start">
          <TextField
            label={t("agent.templates.newId")}
            value={newId}
            onChange={(e) => setNewId(e.target.value)}
            size="small"
            error={Boolean(addError)}
            helperText={addError ?? t("agent.templates.newIdHelp")}
          />
          <Button size="small" variant="outlined" onClick={add} disabled={!newId.trim()}>
            {t("agent.templates.add")}
          </Button>
          {current && (
            <Button size="small" color="error" onClick={remove}>
              {t("agent.templates.remove")}
            </Button>
          )}
        </Stack>
      )}
    </Stack>
  );
}
