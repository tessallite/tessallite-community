/**
 * KpiFormulaEditor — Enhanced textarea with function picker sidebar,
 * debounced validation, template dropdown, and live preview.
 *
 * Follows the same pattern as SqlQueryEditor (textarea + Paper wrapper +
 * action row) and AttributesTab (function picker with insert-to-textarea).
 * No external editor dependency.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  FormControl,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutline";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import RuleIcon from "@mui/icons-material/Rule";
import { useT } from "../../../i18n";
import { kpisApi } from "../../../api/client";
import type {
  Dimension,
  FieldSurfaceScope,
  Kpi,
  KpiAdhocRequest,
  KpiValidationResponse,
  Measure,
} from "../../../api/types";
import type { KpiWizardFormState } from "../types";
import KpiPreviewCard from "../KpiPreviewCard";
import FunctionPicker from "./FunctionPicker";
import { EXPRESSION_TEMPLATES, resolveFormulaTemplate } from "./expressionTemplates";

interface Props {
  form: KpiWizardFormState;
  expression: string;
  targetExpression: string;
  edit?: KpiAdhocRequest["edit"];
  onChange: (expression: string) => void;
  selectionKey?: string;
  onApplyTemplate: (selection: NonNullable<ReturnType<typeof resolveFormulaTemplate>>) => void;
  projectId: string;
  modelId: string;
  measures: Measure[];
  dimensions: Dimension[];
  kpis: Kpi[];
  readOnly?: boolean;
  scope?: FieldSurfaceScope;
  scopeReady?: boolean;
  /** Whether the current expression is complete enough to evaluate live. */
  previewReady?: boolean;
  /** Whether debounced expression validation should run on the current text. */
  validationReady?: boolean;
}

export default function KpiFormulaEditor({
  form,
  expression,
  targetExpression,
  edit,
  onChange,
  selectionKey,
  onApplyTemplate,
  projectId,
  modelId,
  measures,
  dimensions,
  kpis,
  readOnly = false,
  scope,
  scopeReady = true,
  previewReady = scopeReady,
  validationReady = scopeReady,
}: Props) {
  const t = useT();
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [validation, setValidation] = useState<KpiValidationResponse | null>(null);
  const [validating, setValidating] = useState(false);
  const [templateId, setTemplateId] = useState("");

  // --- Debounced validation (300ms) ---
  useEffect(() => {
    if (!validationReady || !expression.trim() || !projectId || !modelId) {
      setValidation(null);
      setValidating(false);
      return;
    }
    let cancelled = false;
    setValidating(true);

    const handle = setTimeout(async () => {
      try {
        const res = await kpisApi.validateExpression(projectId, modelId, {
          expression,
          direction: form.direction,
        });
        if (!cancelled) setValidation(res);
      } catch {
        if (!cancelled) {
          setValidation({
            valid: false,
            errors: [{ code: "network", message: t("kpis.formula.validationNetworkError"), position: null, suggestion: null }],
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
        }
      } finally {
        if (!cancelled) setValidating(false);
      }
    }, 300);

    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [expression, projectId, modelId, form.direction, t, JSON.stringify(scope), selectionKey, validationReady]);

  // --- Insert text at cursor ---
  const insertAtCursor = useCallback(
    (snippet: string) => {
      if (readOnly || !scopeReady) return;
      const ta = textareaRef.current;
      if (!ta) {
        // No ref, just append
        onChange(expression ? `${expression}\n${snippet}` : snippet);
        return;
      }
      const start = ta.selectionStart;
      const end = ta.selectionEnd;
      const before = expression.slice(0, start);
      const after = expression.slice(end);
      const next = before + snippet + after;
      onChange(next);
      // Restore cursor after the inserted text
      requestAnimationFrame(() => {
        ta.focus();
        const pos = start + snippet.length;
        ta.setSelectionRange(pos, pos);
      });
    },
    [expression, onChange, readOnly, scopeReady],
  );

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const template = EXPRESSION_TEMPLATES.find(row => row.id === templateId);
  const resolved = template && resolveFormulaTemplate(template, selectedIds, measures);

  // --- Copy ---
  const handleCopy = () => {
    void navigator.clipboard?.writeText(expression);
  };

  const hasErrors = validation && !validation.valid;
  const isValid = validation?.valid === true;

  return (
    <Box sx={{ display: "flex", gap: 2, minHeight: 300 }}>
      {/* Left sidebar — function picker */}
      <Paper
        variant="outlined"
        sx={{ width: 260, flexShrink: 0, p: 1.5, overflow: "auto" }}
      >
        <Typography variant="caption" fontWeight={600} sx={{ mb: 1, display: "block" }}>
          {t("kpis.formula.functionPickerTitle")}
        </Typography>
        <FunctionPicker onInsert={insertAtCursor} />
      </Paper>

      {/* Right side — textarea + toolbar + validation + preview */}
      <Box sx={{ flex: 1, display: "flex", flexDirection: "column", gap: 1.5 }}>
        {/* Toolbar row */}
        <Box display="flex" flexWrap="wrap" alignItems="center" gap={1}>
          <FormControl size="small" sx={{ minWidth: 200 }}>
            <InputLabel>{t("kpis.formula.templateLabel")}</InputLabel>
            <Select inputProps={{ "aria-label": t("kpis.formula.templateLabel") }}
              value={templateId}
              label={t("kpis.formula.templateLabel")}
              onChange={(e) => { setTemplateId(e.target.value); setSelectedIds([]); }}
              disabled={readOnly || !scopeReady || !measures.length}
            >
              {EXPRESSION_TEMPLATES.map((tpl) => (
                <MenuItem key={tpl.id} value={tpl.id}>
                  {t(tpl.labelKey)}
                </MenuItem>
              ))}
            </Select>
          </FormControl>

          {!measures.length && <Typography variant="caption">{t("kpis.formula.noMeasures")}</Typography>}
          {template && Array.from({ length: template.placeholderCount }, (_, index) => (
            <Select key={index} size="small" displayEmpty disabled={readOnly || !scopeReady}
              inputProps={{ "aria-label": t("kpis.formula.input", { index: index + 1 }) }}
              value={measures.some(m => m.id === selectedIds[index]) ? selectedIds[index] : ""}
              onChange={event => {
                const next = [...selectedIds];
                next[index] = event.target.value;
                setSelectedIds(next);
              }}>
              <MenuItem value="" disabled>{t("kpis.formula.input", { index: index + 1 })}</MenuItem>
              {measures.map(m => <MenuItem key={m.id} value={m.id}>{m.display_name || m.name}</MenuItem>)}
            </Select>
          ))}
          {template && <Button disabled={!resolved || readOnly || !scopeReady}
            onClick={() => {
              if (resolved) onApplyTemplate(resolved);
              setTemplateId("");
              setSelectedIds([]);
            }}>{t("templateGallery.useTemplate")}</Button>}

          <Box flexGrow={1} />

          {/* Validation status indicator */}
          {validating && <CircularProgress size={16} />}
          {!validating && isValid && (
            <Tooltip title={t("kpis.formula.validExpression")}>
              <CheckCircleOutlineIcon fontSize="small" color="success" />
            </Tooltip>
          )}
          {!validating && hasErrors && (
            <Tooltip title={t("kpis.formula.invalidExpression")}>
              <ErrorOutlineIcon fontSize="small" color="error" />
            </Tooltip>
          )}

          <Tooltip title={t("kpis.formula.copyExpression")}>
            <span>
              <IconButton size="small" onClick={handleCopy} disabled={!expression.trim()}>
                <ContentCopyIcon fontSize="small" />
              </IconButton>
            </span>
          </Tooltip>
        </Box>

        {/* Expression textarea (SqlQueryEditor pattern) */}
        <Paper
          variant="outlined"
          sx={{
            p: 0,
            "& textarea": {
              fontFamily: "JetBrains Mono, monospace",
              fontSize: 13,
              padding: "10px",
              border: "none",
              outline: "none",
              width: "100%",
              minHeight: 120,
              resize: "vertical",
              boxSizing: "border-box",
              backgroundColor: "transparent",
              color: "#212121",
            },
          }}
        >
          <textarea
            ref={textareaRef}
            value={expression}
            onChange={(e) => onChange(e.target.value)}
            spellCheck={false}
            placeholder={t("kpis.formula.placeholder")}
            readOnly={readOnly}
          />
        </Paper>

        {/* Validation results */}
        {validating && (
          <Typography variant="caption" color="text.secondary">
            {t("kpis.formula.validating")}
          </Typography>
        )}

        {!validating && isValid && (
          <Alert severity="success" sx={{ py: 0.25 }}>
            {t("kpis.formula.validExpression")}
            {validation.referenced_measures.length > 0 && (
              <Typography variant="caption" display="block" mt={0.5}>
                {t("kpis.formula.referencedMeasures")}: {validation.referenced_measures.join(", ")}
              </Typography>
            )}
          </Alert>
        )}

        {!validating && hasErrors && validation.errors.length > 0 && (
          <Alert severity="error" sx={{ py: 0.25 }}>
            {validation.errors.map((e, i) => (
              <Typography key={i} variant="caption" display="block">
                {e.message}
                {e.suggestion && (
                  <Button
                    size="small"
                    sx={{ ml: 1, textTransform: "none", fontSize: 11, py: 0 }}
                    onClick={() => {
                      if (e.suggestion) onChange(e.suggestion);
                    }}
                  >
                    {t("kpis.formula.applySuggestion")}
                  </Button>
                )}
              </Typography>
            ))}
          </Alert>
        )}

        {!validating && validation && validation.warnings.length > 0 && (
          <Alert severity="warning" sx={{ py: 0.25 }}>
            {validation.warnings.map((w, i) => (
              <Typography key={i} variant="caption" display="block">
                {w.message}
              </Typography>
            ))}
          </Alert>
        )}

        {/* Live preview */}
        <KpiPreviewCard
          key={selectionKey}
          form={form}
          expression={expression}
          targetExpression={targetExpression}
          edit={edit}
          projectId={projectId}
          modelId={modelId}
          scope={scope}
          scopeReady={previewReady}
        />
      </Box>
    </Box>
  );
}
