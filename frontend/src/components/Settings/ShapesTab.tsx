import { useEffect, useMemo, useRef, useState } from "react";
import { useT } from "../../i18n";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  FormControl,
  FormControlLabel,
  InputLabel,
  List,
  ListItem,
  ListItemText,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import AutoAwesomeOutlined from "@mui/icons-material/AutoAwesomeOutlined";
import {
  ShapeValidationResponse,
  agentApi,
} from "../../api/agentApi";
import { useConfirm } from "../Confirm";
import ShapeResultRules from "./ShapeResultRules";
import QuestionTemplatesEditor from "./QuestionTemplatesEditor";
import {
  addClonedShape,
  allowedCharts,
  countChoices,
  displayName,
  findListed,
  isShapeDocument,
  listEditable,
  localProblems,
  patchEntry,
  patchMatchCount,
  patchMatchValues,
  removeEditableShape,
  rewriteChartBinding,
  seedOriginalBindings,
  serializeDocument,
  setOptionalText,
  valueRuleFromMatch,
  type RendererBinding,
  type ShapeDocument,
  type ValueRule,
} from "./shapesForm";

type Props = {
  projectId: string;
  savedDocument: Record<string, unknown> | null;
  storedWarning?: string | null;
  text: string;
  error: string | null;
  dirty: boolean;
  onTextChange: (text: string) => void;
  onError: (error: string | null) => void;
  onDirty: (dirty: boolean) => void;
};

/** Quiet period after the last JSON-editor keystroke before the document is parsed. */
export const SHAPES_PARSE_DEBOUNCE_MS = 250;

const FIELD_SX = { "& .MuiInputBase-root": { minHeight: 44 } };
const CHART_IDS = [
  "kpi",
  "bar",
  "h_bar",
  "pie",
  "grouped_bar",
  "stacked_bar",
  "line",
  "multi_line",
  "multi_line_wide",
  "table",
] as const;

export function parseShapesText(text: string): {
  value: Record<string, unknown> | null;
  error: string | null;
} {
  if (!text.trim()) return { value: null, error: null };
  try {
    const parsed: unknown = JSON.parse(text);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { value: null, error: "root_not_object" };
    }
    return { value: parsed as Record<string, unknown>, error: null };
  } catch {
    return { value: null, error: "invalid_json" };
  }
}

export default function ShapesTab({
  projectId,
  savedDocument,
  storedWarning,
  text,
  error,
  dirty,
  onTextChange,
  onError,
  onDirty,
}: Props) {
  const t = useT();
  const confirm = useConfirm();
  const revisionRef = useRef(0);
  const originalBindings = useRef(new Map<string, RendererBinding>());
  const prevDirty = useRef(dirty);
  const [mode, setMode] = useState<"builtin" | "custom">(text.trim() ? "custom" : "builtin");
  const [selected, setSelected] = useState("");
  const [valueRule, setValueRule] = useState<ValueRule>("any");
  const [moreOpen, setMoreOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [newId, setNewId] = useState("");
  const [showJson, setShowJson] = useState(false);
  const [notice, setNotice] = useState<{ text: string; kind: "warning" | "error" | "info" } | null>(null);
  const [review, setReview] = useState<ShapeValidationResponse | "stale" | null>(null);

  const defaultsQuery = useQuery({
    queryKey: ["agent-shape-defaults", projectId],
    queryFn: () => agentApi.getDefaultShapes(projectId),
  });

  // QSE-14 / Bug-10091: the document is ~44 KB. Parse it once per settled
  // text, never on every render or keystroke: text typed into the JSON editor
  // is parsed 250 ms after the last keystroke; a form edit already holds the
  // document it serialised, so it is reused instead of parsed again.
  const emittedRef = useRef<{ text: string; doc: ShapeDocument } | null>(null);
  const typedRef = useRef<string | null>(null);
  const [settledText, setSettledText] = useState(text);
  const typing = text !== settledText && typedRef.current === text;
  useEffect(() => {
    if (text === settledText) return;
    if (typedRef.current !== text) {
      setSettledText(text);
      return;
    }
    const handle = window.setTimeout(() => setSettledText(text), SHAPES_PARSE_DEBOUNCE_MS);
    return () => window.clearTimeout(handle);
  }, [text, settledText]);
  const parseSource = typing ? settledText : text;
  const parsed = useMemo(() => {
    const emitted = emittedRef.current;
    if (emitted && emitted.text === parseSource) return { value: emitted.doc, error: null };
    return parseShapesText(parseSource);
  }, [parseSource]);
  const customDoc =
    parsed.value && isShapeDocument(parsed.value) ? parsed.value : null;
  const defaultsDoc =
    defaultsQuery.data && isShapeDocument(defaultsQuery.data)
      ? defaultsQuery.data
      : null;
  const defaultsText = useMemo(
    () => (defaultsDoc ? serializeDocument(defaultsDoc) : ""),
    [defaultsDoc],
  );
  const workingDoc = mode === "custom" ? customDoc ?? defaultsDoc : defaultsDoc;
  const fieldsDisabled = mode === "builtin";

  useEffect(() => {
    if (defaultsDoc) seedOriginalBindings(defaultsDoc, originalBindings.current);
    if (customDoc) seedOriginalBindings(customDoc, originalBindings.current);
  }, [defaultsDoc, customDoc]);

  useEffect(() => {
    if (prevDirty.current && !dirty) {
      setMode(text.trim() ? "custom" : "builtin");
      setAddOpen(false);
      setNotice(null);
      setReview(null);
    }
    prevDirty.current = dirty;
  }, [dirty, text]);

  useEffect(() => {
    if (mode !== "custom" || text.trim() || !defaultsDoc) return;
    applyText(serializeDocument(defaultsDoc));
    // applyText is stable in behaviour; run when custom mode still has no document.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, defaultsDoc, text]);

  const editable = useMemo(
    () => (workingDoc ? listEditable(workingDoc) : []),
    [workingDoc],
  );

  useEffect(() => {
    if (!workingDoc) return;
    if (!findListed(workingDoc, selected)) {
      const listed = listEditable(workingDoc);
      const preferred = listed.find((item) => item.entry.id === "single_category_breakdown");
      const first = preferred?.entry.id ?? listed[0]?.entry.id ?? "";
      setSelected(first);
      const entry = first ? findListed(workingDoc, first)?.entry : undefined;
      setValueRule(entry ? valueRuleFromMatch(entry.match) : "any");
    }
  }, [workingDoc, selected]);

  const current = workingDoc && selected ? findListed(workingDoc, selected) : undefined;

  useEffect(() => {
    if (mode !== "custom") {
      onError(null);
      return;
    }
    if (parsed.error) {
      onError(parsed.error);
      return;
    }
    if (!parsed.value || !isShapeDocument(parsed.value)) {
      onError(parsed.value ? "root_not_object" : null);
      return;
    }
    const listed = findListed(parsed.value, selected);
    const exactEmpty =
      valueRule === "exact" && listed?.entry.match.values === undefined;
    const problems = localProblems(parsed.value, t, { valueRule, exactEmpty });
    onError(problems.length ? "local_problems" : null);
  }, [mode, parsed, valueRule, selected, t, onError]);

  function applyText(next: string) {
    revisionRef.current += 1;
    onTextChange(next);
    onDirty(true);
    setReview(null);
  }

  function emit(next: ShapeDocument) {
    const serialized = serializeDocument(next);
    emittedRef.current = { text: serialized, doc: next };
    applyText(serialized);
    setNotice(null);
  }

  function formProblems(): string[] {
    if (mode !== "custom" || !customDoc) return [];
    const exactEmpty =
      valueRule === "exact" && current?.entry.match.values === undefined;
    return localProblems(customDoc, t, { valueRule, exactEmpty });
  }

  async function selectBuiltin() {
    if (mode === "builtin") return;
    if (dirty) {
      const ok = await confirm({
        title: t("agent.shapes.discardBuiltinTitle"),
        message: t("agent.shapes.discardBuiltin"),
        confirmLabel: t("agent.shapes.useBuiltin"),
        destructive: true,
      });
      if (!ok) return;
    }
    setMode("builtin");
    setAddOpen(false);
    revisionRef.current += 1;
    onTextChange("");
    onError(null);
    onDirty(true);
    setReview(null);
    setNotice(null);
  }

  function selectCustom() {
    if (mode === "custom") return;
    setMode("custom");
    if (!text.trim() && defaultsDoc) {
      applyText(serializeDocument(defaultsDoc));
    }
  }

  function changeSelected(nextId: string) {
    const problems = formProblems();
    if (problems.length) {
      setNotice({ text: problems.join(" "), kind: "error" });
      return;
    }
    setSelected(nextId);
    setAddOpen(false);
    setNotice(null);
    const entry = workingDoc ? findListed(workingDoc, nextId)?.entry : undefined;
    setValueRule(entry ? valueRuleFromMatch(entry.match) : "any");
  }

  function patchCurrent(updater: (entry: NonNullable<typeof current>["entry"]) => NonNullable<typeof current>["entry"]) {
    if (!customDoc || !current || fieldsDisabled) return;
    emit(patchEntry(customDoc, current.entry.id, updater));
  }

  const validate = useMutation({
    mutationFn: async () => {
      const problems = formProblems();
      if (problems.length) {
        throw Object.assign(new Error("local"), { local: problems });
      }
      if (!customDoc) {
        throw Object.assign(new Error("local"), {
          local: [t("agent.shapes.rootNotObject")],
        });
      }
      const revision = revisionRef.current;
      const result = await agentApi.validateShapes(projectId, customDoc);
      return { result, revision };
    },
    onSuccess: ({ result, revision }) => {
      if (revision !== revisionRef.current) {
        setReview("stale");
        return;
      }
      setReview(result);
      setNotice(null);
    },
    onError: (err: { local?: string[] }) => {
      if (err.local) setNotice({ text: err.local.join(" "), kind: "error" });
    },
  });

  async function addShape() {
    if (!customDoc || !current) return;
    const problems = formProblems();
    if (problems.length) {
      setNotice({ text: problems.join(" "), kind: "error" });
      return;
    }
    const result = addClonedShape(customDoc, current.entry.id, newId);
    if (!result.ok) {
      setNotice({
        text: result.error === "duplicate" ? t("agent.shapes.idTaken") : t("agent.shapes.idInvalid"),
        kind: "error",
      });
      return;
    }
    const sourceBinding =
      originalBindings.current.get(current.entry.id) ?? current.entry.renderer_binding ?? {};
    originalBindings.current.set(result.id, { ...sourceBinding });
    setSelected(result.id);
    setValueRule(valueRuleFromMatch(findListed(result.doc, result.id)?.entry.match ?? {}));
    setAddOpen(false);
    setNewId("");
    setMoreOpen(true);
    emit(result.doc);
    setNotice({ text: t("agent.shapes.addedMatchWarning"), kind: "warning" });
  }

  async function removeShape() {
    if (!customDoc || !current) return;
    const listed = listEditable(customDoc);
    if (listed.length <= 1) {
      setNotice({ text: t("agent.shapes.keepOne"), kind: "error" });
      return;
    }
    const ok = await confirm({
      title: t("agent.shapes.removeConfirmTitle"),
      message: t("agent.shapes.removeConfirm", { name: displayName(current.entry, t) }),
      confirmLabel: t("agent.shapes.remove"),
      destructive: true,
    });
    if (!ok) return;
    const result = removeEditableShape(customDoc, current.entry.id);
    if (!result.ok) {
      setNotice({ text: t("agent.shapes.keepOne"), kind: "error" });
      return;
    }
    setSelected(result.nextId);
    const nextEntry = findListed(result.doc, result.nextId)?.entry;
    setValueRule(nextEntry ? valueRuleFromMatch(nextEntry.match) : "any");
    emit(result.doc);
  }

  const parseMessage =
    error === "invalid_json"
      ? t("agent.shapes.invalidJson")
      : error === "root_not_object"
        ? t("agent.shapes.rootNotObject")
        : error === "local_problems"
          ? formProblems().join(" ")
          : null;

  const jsonNeedsEditor =
    mode === "custom" && (Boolean(parsed.error) || (Boolean(parsed.value) && !customDoc));
  const match = current?.entry.match ?? {};
  const originalBinding =
    (current && originalBindings.current.get(current.entry.id)) ||
    current?.entry.renderer_binding ||
    {};
  const chartOptions = current ? allowedCharts(current.entry, originalBinding) : ["table"];
  const chartValue = current?.entry.renderer_binding?.chart || "table";

  return (
    <Stack spacing={2}>
      <Box>
        <Typography variant="h6" component="h2">
          {t("agent.shapes.title")}
        </Typography>
        <Typography variant="body2" color="text.secondary">
          {t("agent.shapes.help")}
        </Typography>
      </Box>

      <RadioGroup
        row
        value={mode}
        onChange={(_, value) => {
          if (value === "builtin") void selectBuiltin();
          else selectCustom();
        }}
        aria-label={t("agent.shapes.modeGroup")}
      >
        <FormControlLabel
          value="builtin"
          control={<Radio size="small" />}
          label={<Typography variant="body2">{t("agent.shapes.useBuiltin")}</Typography>}
        />
        <FormControlLabel
          value="custom"
          control={<Radio size="small" />}
          label={<Typography variant="body2">{t("agent.shapes.customise")}</Typography>}
        />
      </RadioGroup>

      {mode === "builtin" && (
        <Alert severity="info">{t("agent.shapes.builtinHelp")}</Alert>
      )}

      {defaultsQuery.isError && <Alert severity="error">{t("agent.shapes.loadFailed")}</Alert>}
      {defaultsQuery.isLoading && !workingDoc && (
        <Box sx={{ py: 2, textAlign: "center" }}>
          <CircularProgress size={22} />
        </Box>
      )}

      {workingDoc && current && (
        <Stack spacing={2.1} sx={{ minWidth: 0 }}>
          <Stack direction="row" spacing={1} alignItems="center">
            <FormControl fullWidth size="medium" sx={FIELD_SX} disabled={false}>
              <InputLabel id="qs-shape-label">{t("agent.shapes.shape")}</InputLabel>
              <Select
                labelId="qs-shape-label"
                label={t("agent.shapes.shape")}
                value={selected}
                onChange={(e) => changeSelected(String(e.target.value))}
              >
                {editable.map(({ entry }) => (
                  <MenuItem key={entry.id} value={entry.id}>
                    {displayName(entry, t)}
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <Button
              variant="text"
              size="small"
              onClick={() => {
                setAddOpen((open) => !open);
                if (!addOpen && current) {
                  setNewId("");
                }
              }}
              disabled={fieldsDisabled}
            >
              {t("agent.shapes.add")}
            </Button>
          </Stack>

          <Collapse in={addOpen && !fieldsDisabled}>
            <Stack spacing={2} sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 2 }}>
              <Typography variant="caption" color="text.secondary">
                {t("agent.shapes.addHelp", { name: displayName(current.entry, t) })}
              </Typography>
              <TextField
                label={t("agent.shapes.addId")}
                value={newId}
                onChange={(e) => setNewId(e.target.value)}
                placeholder={t("agent.shapes.addIdPlaceholder")}
                autoComplete="off"
                spellCheck={false}
                sx={FIELD_SX}
              />
              <Typography variant="caption" color="text.secondary">
                {t("agent.shapes.newShapeDistinct")}
              </Typography>
              <Stack direction="row" spacing={1} justifyContent="flex-end">
                <Button size="small" onClick={() => setAddOpen(false)}>
                  {t("agent.shapes.addCancel")}
                </Button>
                <Button size="small" variant="outlined" onClick={() => void addShape()}>
                  {t("agent.shapes.addCreate")}
                </Button>
              </Stack>
            </Stack>
          </Collapse>

          <Stack direction="row" spacing={1} alignItems="flex-start">
            <Typography variant="caption" color="text.secondary" sx={{ flex: 1, pt: 0.5 }}>
              {matchLine(match, t)}
            </Typography>
            <Button size="small" variant="text" onClick={() => setMoreOpen((open) => !open)}>
              {t("agent.shapes.moreSettings")}
            </Button>
          </Stack>

          <Collapse in={moreOpen}>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                gap: 2,
              }}
            >
              <TextField
                label={t("agent.shapes.description")}
                value={current.entry.description ?? ""}
                onChange={(e) =>
                  patchCurrent((entry) => setOptionalText(entry, "description", e.target.value))
                }
                placeholder={t("agent.shapes.descriptionPlaceholder")}
                disabled={fieldsDisabled}
                sx={{ ...FIELD_SX, gridColumn: "1 / -1" }}
              />
              <CountSelect
                id="qs-categories"
                label={t("agent.shapes.categories")}
                value={match.categories}
                disabled={fieldsDisabled}
                onChange={(raw) =>
                  patchCurrent((entry) => ({
                    ...entry,
                    match: patchMatchCount(entry.match, "categories", raw),
                  }))
                }
                notRestricted={t("agent.shapes.notRestricted")}
              />
              <CountSelect
                id="qs-temporal"
                label={t("agent.shapes.timeFields")}
                value={match.temporal}
                disabled={fieldsDisabled}
                onChange={(raw) =>
                  patchCurrent((entry) => ({
                    ...entry,
                    match: patchMatchCount(entry.match, "temporal", raw),
                  }))
                }
                notRestricted={t("agent.shapes.notRestricted")}
              />
              <CountSelect
                id="qs-axes"
                label={t("agent.shapes.groupingFields")}
                value={match.axes}
                disabled={fieldsDisabled}
                onChange={(raw) =>
                  patchCurrent((entry) => ({
                    ...entry,
                    match: patchMatchCount(entry.match, "axes", raw),
                  }))
                }
                notRestricted={t("agent.shapes.notRestricted")}
              />
              <FormControl fullWidth disabled={fieldsDisabled} sx={FIELD_SX}>
                <InputLabel id="qs-value-rule">{t("agent.shapes.valueRule")}</InputLabel>
                <Select
                  labelId="qs-value-rule"
                  label={t("agent.shapes.valueRule")}
                  value={valueRule}
                  onChange={(e) => {
                    const next = e.target.value as ValueRule;
                    setValueRule(next);
                    patchCurrent((entry) => ({
                      ...entry,
                      match: patchMatchValues(
                        entry.match,
                        next,
                        next === "exact" ? String(entry.match.values ?? "") : String(entry.match.min_values ?? ""),
                        String(entry.match.max_values ?? ""),
                      ),
                    }));
                  }}
                >
                  <MenuItem value="any">{t("agent.shapes.valueRuleAny")}</MenuItem>
                  <MenuItem value="exact">{t("agent.shapes.valueRuleExact")}</MenuItem>
                  <MenuItem value="range">{t("agent.shapes.valueRuleRange")}</MenuItem>
                </Select>
              </FormControl>
              {valueRule !== "any" && (
                <TextField
                  label={valueRule === "exact" ? t("agent.shapes.valueExact") : t("agent.shapes.valueMin")}
                  type="number"
                  value={
                    valueRule === "exact"
                      ? match.values ?? ""
                      : match.min_values ?? ""
                  }
                  onChange={(e) =>
                    patchCurrent((entry) => ({
                      ...entry,
                      match: patchMatchValues(
                        entry.match,
                        valueRule,
                        e.target.value,
                        String(entry.match.max_values ?? ""),
                      ),
                    }))
                  }
                  disabled={fieldsDisabled}
                  inputProps={{ min: 0, step: 1 }}
                  placeholder={valueRule === "exact" ? undefined : t("agent.shapes.noMinimum")}
                  sx={FIELD_SX}
                />
              )}
              {valueRule === "range" && (
                <TextField
                  label={t("agent.shapes.valueMax")}
                  type="number"
                  value={match.max_values ?? ""}
                  onChange={(e) =>
                    patchCurrent((entry) => ({
                      ...entry,
                      match: patchMatchValues(
                        entry.match,
                        valueRule,
                        String(entry.match.min_values ?? ""),
                        e.target.value,
                      ),
                    }))
                  }
                  disabled={fieldsDisabled}
                  inputProps={{ min: 0, step: 1 }}
                  placeholder={t("agent.shapes.noMaximum")}
                  sx={FIELD_SX}
                />
              )}
              <Typography variant="caption" color="text.secondary" sx={{ gridColumn: "1 / -1" }}>
                {t("agent.shapes.valueRuleHelp")}
              </Typography>
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                sx={{ gridColumn: "1 / -1" }}
              >
                <Typography variant="caption" color="text.secondary" sx={{ fontFamily: "monospace" }}>
                  {current.entry.id}
                </Typography>
                <Button
                  color="error"
                  size="small"
                  onClick={() => void removeShape()}
                  disabled={fieldsDisabled}
                >
                  {t("agent.shapes.remove")}
                </Button>
              </Stack>
            </Box>
          </Collapse>

          <FormControl fullWidth disabled={fieldsDisabled} sx={FIELD_SX}>
            <InputLabel id="qs-chart-label">{t("agent.shapes.chart")}</InputLabel>
            <Select
              labelId="qs-chart-label"
              label={t("agent.shapes.chart")}
              value={chartValue}
              onChange={(e) => {
                const chart = String(e.target.value);
                patchCurrent((entry) =>
                  rewriteChartBinding(entry, chart, originalBinding),
                );
              }}
            >
              {chartOptions.map((chart) => (
                <MenuItem key={chart} value={chart}>
                  {CHART_IDS.includes(chart as (typeof CHART_IDS)[number])
                    ? t(`agent.shapes.charts.${chart}`)
                    : chart}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          <ShapeResultRules
            entry={current.entry}
            disabled={fieldsDisabled}
            onChange={patchCurrent}
          />

          <TextField
            label={t("agent.shapes.planning")}
            value={current.entry.planner_instructions ?? ""}
            onChange={(e) =>
              patchCurrent((entry) => setOptionalText(entry, "planner_instructions", e.target.value))
            }
            placeholder={t("agent.shapes.planningPlaceholder")}
            multiline
            minRows={3}
            disabled={fieldsDisabled}
            sx={FIELD_SX}
          />
          <TextField
            label={t("agent.shapes.narration")}
            value={current.entry.narration_instructions ?? ""}
            onChange={(e) =>
              patchCurrent((entry) => setOptionalText(entry, "narration_instructions", e.target.value))
            }
            placeholder={t("agent.shapes.narrationPlaceholder")}
            multiline
            minRows={2}
            disabled={fieldsDisabled}
            sx={FIELD_SX}
          />
          <Typography variant="caption" color="text.secondary">
            {t("agent.shapes.qualityNote")}
          </Typography>
        </Stack>
      )}

      <QuestionTemplatesEditor doc={workingDoc} builtin={defaultsDoc} disabled={fieldsDisabled} onChange={emit} />

      <Stack direction="row" spacing={1.5} alignItems="center">
        <Button
          variant="outlined"
          size="small"
          startIcon={validate.isPending ? <CircularProgress size={14} /> : <AutoAwesomeOutlined />}
          onClick={() => validate.mutate()}
          disabled={
            fieldsDisabled
            || validate.isPending
            || Boolean(parsed.error)
            || !customDoc
          }
        >
          {t("agent.shapes.reviewWithAi")}
        </Button>
        <Typography variant="caption" color="text.secondary" sx={{ flex: 1 }}>
          {t("agent.shapes.reviewHint")}
        </Typography>
      </Stack>

      <Alert severity="info">
        {savedDocument === null ? t("agent.shapes.usingBuiltIn") : t("agent.shapes.usingCustom")}
        {dirty ? ` — ${t("agent.shapes.unsaved")}` : ""}
      </Alert>
      {parseMessage && <Alert severity="error">{parseMessage}</Alert>}
      {storedWarning && <Alert severity="warning">{t("agent.shapes.storedInvalid")}</Alert>}
      {validate.isError && !("local" in ((validate.error as { local?: string[] }) ?? {})) && (
        <Alert severity="error">{t("agent.shapes.validateFailed")}</Alert>
      )}
      {notice && (
        <Alert severity={notice.kind === "error" ? "error" : notice.kind} role="status">
          {notice.text}
        </Alert>
      )}
      {review === "stale" && <Alert severity="warning">{t("agent.shapes.reviewStale")}</Alert>}
      {review && review !== "stale" && <ReviewAlert review={review} />}

      <Box>
        <Button size="small" variant="text" onClick={() => setShowJson((open) => !open)}>
          {showJson || jsonNeedsEditor ? t("agent.shapes.hideJson") : t("agent.shapes.showJson")}
        </Button>
      </Box>
      {(showJson || jsonNeedsEditor) && (
        <TextField
          label={t("agent.shapes.document")}
          value={mode === "builtin" ? defaultsText : text}
          onChange={(e) => {
            if (fieldsDisabled) return;
            typedRef.current = e.target.value;
            applyText(e.target.value);
          }}
          multiline
          minRows={8}
          maxRows={24}
          fullWidth
          InputProps={{ readOnly: fieldsDisabled && !jsonNeedsEditor }}
          inputProps={{ spellCheck: false, style: { fontFamily: "monospace", fontSize: 12 } }}
        />
      )}

      <Typography variant="caption" color="text.secondary">
        {t("agent.shapes.saveHint")}
      </Typography>
    </Stack>
  );
}

function CountSelect({
  id,
  label,
  value,
  disabled,
  onChange,
  notRestricted,
}: {
  id: string;
  label: string;
  value: number | undefined;
  disabled: boolean;
  onChange: (raw: string) => void;
  notRestricted: string;
}) {
  return (
    <FormControl fullWidth disabled={disabled} sx={FIELD_SX}>
      <InputLabel id={`${id}-label`}>{label}</InputLabel>
      <Select
        labelId={`${id}-label`}
        label={label}
        value={value === undefined ? "" : String(value)}
        onChange={(e) => onChange(String(e.target.value))}
      >
        <MenuItem value="">{notRestricted}</MenuItem>
        {countChoices(value).map((n) => (
          <MenuItem key={n} value={String(n)}>
            {String(n)}
          </MenuItem>
        ))}
      </Select>
    </FormControl>
  );
}

function matchLine(
  match: { temporal?: number; categories?: number; axes?: number; values?: number; min_values?: number; max_values?: number },
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const parts: string[] = [];
  for (const [key, label] of [
    ["temporal", "agent.shapes.timeFieldsCount"],
    ["categories", "agent.shapes.categoryFieldsCount"],
    ["axes", "agent.shapes.groupingFieldsCount"],
  ] as const) {
    const n = match[key];
    if (n !== undefined) parts.push(t(label, { count: n }));
  }
  if (match.values !== undefined) {
    parts.push(t("agent.shapes.measure", { count: match.values }));
  } else if (match.min_values !== undefined || match.max_values !== undefined) {
    if (match.min_values !== undefined && match.max_values !== undefined) {
      parts.push(t("agent.shapes.measureRange", { min: match.min_values, max: match.max_values }));
    } else if (match.min_values !== undefined) {
      parts.push(t("agent.shapes.measureMinCount", { count: match.min_values }));
    } else {
      parts.push(t("agent.shapes.measureMaxCount", { count: match.max_values ?? 0 }));
    }
  }
  return t("agent.shapes.matchesPrefix") + (parts.join(" · ") || t("agent.shapes.noCountRestrictions"));
}

function ReviewAlert({ review }: { review: ShapeValidationResponse }) {
  const t = useT();
  const structural = review.structural_errors ?? [];
  const severity =
    structural.length > 0
      ? "error"
      : review.review_status === "unavailable"
        ? "warning"
        : review.ok
          ? "success"
          : "warning";
  const message =
    structural.length > 0
      ? structural.join("\n")
      : review.review_status === "unavailable"
        ? t("agent.shapes.reviewUnavailable")
        : review.ok
          ? t("agent.shapes.reviewOk")
          : t("agent.shapes.reviewFindings");
  return (
    <Box>
      <Alert severity={severity} sx={{ whiteSpace: "pre-line" }}>
        {message}
      </Alert>
      {review.findings.length > 0 && (
        <List dense>
          {review.findings.map((f, i) => (
            <ListItem key={i}>
              <ListItemText
                primary={`${f.severity.toUpperCase()}${f.entry_id ? ` (${f.entry_id})` : ""}`}
                secondary={f.message}
              />
            </ListItem>
          ))}
        </List>
      )}
    </Box>
  );
}
