/**
 * TranslationsPanel - names, descriptions and glossary terms of the model in
 * other languages.
 *
 * The server owns the list of translatable texts and the stored translations.
 * This panel joins the two for one language, so every text shows its original
 * beside an editable translation.
 */
import { useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Box, Button, Chip, CircularProgress, IconButton, LinearProgress, MenuItem, Stack,
  Table, TableBody, TableCell, TableContainer, TableHead, TablePagination, TableRow,
  TextField, Tooltip, Typography,
} from "@mui/material";
import CheckIcon from "@mui/icons-material/Check";
import ClearIcon from "@mui/icons-material/Clear";
import {
  translationsApi, type TranslatableText, type TranslationInput, type TranslationRecord,
} from "../../api/client";
import { useCanAuthorModel } from "../../auth/useCanAuthorModel";
import { useT } from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";
import { localeDirection } from "../../theme/direction";
import { extractApiError } from "../../utils/extractApiError";
import { PREVIEW_LOCALES } from "../LocaleSelector";
import { downloadBlob } from "./MeasureQueryPanel/export/download";

type RowStatus = "missing" | "draft" | "done";
interface Row {
  key: string;
  source: TranslatableText;
  saved?: TranslationRecord;
  text: string;
  changed: boolean;
  status: RowStatus;
}

const KINDS = ["dimension", "measure", "glossary_entry", "model"];
const STATUSES: RowStatus[] = ["missing", "draft", "done"];

const textKey = (item: { entity_type: string; entity_id: string; field_name: string }) =>
  `${item.entity_type}|${item.entity_id}|${item.field_name}`;

export default function TranslationsPanel() {
  const t = useT();
  const { projectId = "", modelId = "" } = useParams<{ projectId: string; modelId: string }>();
  const canEdit = useCanAuthorModel();
  const qc = useQueryClient();
  const displayLocale = useBuilderStore((s) => s.displayLocale);
  const [locale, setLocale] = useState(
    () => PREVIEW_LOCALES.find(({ code }) => code === displayLocale?.split("-")[0])?.code ?? PREVIEW_LOCALES[0].code,
  );
  const [kind, setKind] = useState("");
  const [status, setStatus] = useState<RowStatus | "">("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(25);
  // Unsaved text by language and field, so changing the language keeps it.
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [notice, setNotice] = useState<{ severity: "success" | "warning" | "error"; text: string } | null>(null);
  const stopDraft = useRef(false);
  const fileInput = useRef<HTMLInputElement>(null);

  // The names and terms change in other panels, so read them on every visit.
  const sources = useQuery({
    queryKey: ["translations", projectId, modelId, "sources"],
    queryFn: () => translationsApi.sources(projectId, modelId),
    refetchOnMount: "always",
  });
  const saved = useQuery({
    queryKey: ["translations", projectId, modelId, "draft", locale],
    queryFn: () => translationsApi.list(projectId, modelId, { locale }),
    refetchOnMount: "always",
  });

  const rows = useMemo<Row[]>(() => {
    // Without the saved translations every text would look missing.
    if (!saved.data) return [];
    const byText = new Map(saved.data.map((record) => [textKey(record), record]));
    return (sources.data?.items ?? []).map((source) => {
      const record = byText.get(textKey(source));
      const key = `${locale}|${textKey(source)}`;
      const text = edits[key] ?? record?.translated_text ?? "";
      return {
        key, source, saved: record, text,
        changed: text.trim() !== (record?.translated_text ?? ""),
        status: !record ? "missing" : record.source === "llm" ? "draft" : "done",
      };
    });
  }, [sources.data, saved.data, edits, locale]);

  const query = search.trim().toLowerCase();
  const matching = rows.filter(({ source, text }) =>
    (!kind || source.entity_type === kind)
    && (!query || `${source.text}\n${text}`.toLowerCase().includes(query)));
  const visible = status ? matching.filter((row) => row.status === status) : matching;
  const lastPage = Math.max(0, Math.ceil(visible.length / rowsPerPage) - 1);
  const shown = visible.slice(Math.min(page, lastPage) * rowsPerPage, (Math.min(page, lastPage) + 1) * rowsPerPage);
  const done = rows.filter((row) => row.status === "done").length;
  const missing = matching.filter((row) => row.status === "missing" && !row.changed);
  const shownDrafts = shown.filter((row) => row.status === "draft" && row.text.trim());
  const changed = rows.filter((row) => row.changed);

  const refresh = () => qc.invalidateQueries({ queryKey: ["translations", projectId, modelId] });
  const fail = (error: unknown) =>
    setNotice({ severity: "error", text: extractApiError(error, t("translations.failed")) });

  function forget(keys: string[]) {
    setEdits((current) => Object.fromEntries(Object.entries(current).filter(([key]) => !keys.includes(key))));
  }

  // Saving is a person's decision, so the stored text counts as reviewed.
  const save = useMutation({
    mutationFn: async (selection: Row[]) => {
      const filled = selection.filter((row) => row.text.trim());
      const errors: string[] = [];
      if (filled.length) {
        const result = await translationsApi.bulkUpsert(projectId, modelId, filled.map<TranslationInput>((row) => ({
          entity_type: row.source.entity_type, entity_id: row.source.entity_id, field_name: row.source.field_name,
          locale, translated_text: row.text.trim(), source: "user",
        })));
        errors.push(...result.errors);
      }
      for (const row of selection) {
        if (!row.text.trim() && row.saved) await translationsApi.delete(projectId, modelId, row.saved.id);
      }
      return errors;
    },
    onSuccess: async (errors, selection) => {
      await refresh();
      if (errors.length) {
        setNotice({ severity: "warning", text: errors.join(" ") });
        return;
      }
      forget(selection.map((row) => row.key));
      setNotice({ severity: "success", text: t("translations.saved", { count: selection.length }) });
    },
    onError: (error) => { void refresh(); fail(error); },
  });

  const upload = useMutation({
    mutationFn: (file: File) => translationsApi.importFile(projectId, modelId, file),
    onSuccess: async (result) => {
      await refresh();
      setNotice({
        severity: result.skipped ? "warning" : "success",
        text: [t("translations.imported", { count: result.imported }),
          ...(result.skipped ? [t("translations.importSkipped", { count: result.skipped }), ...result.errors.slice(0, 5)] : []),
        ].join(" "),
      });
    },
    onError: fail,
  });

  const download = useMutation({
    mutationFn: async (format: "csv" | "json") =>
      downloadBlob(`translations-${locale}.${format}`, await translationsApi.exportFile(projectId, modelId, format, locale)),
    onError: fail,
  });

  /** Drafts in short requests: progress is visible and one failure keeps the rest. */
  async function draftMissing() {
    const size = sources.data?.draft_batch_size ?? 25;
    const fields = missing.map(({ source: { entity_type, entity_id, field_name } }) => ({ entity_type, entity_id, field_name }));
    const errors = new Set<string>();
    let drafted = 0;
    let failedInARow = 0;
    stopDraft.current = false;
    setNotice(null);
    try {
      for (let start = 0; start < fields.length && !stopDraft.current && failedInARow < 2; start += size) {
        setProgress({ done: start, total: fields.length });
        const result = await translationsApi.bootstrap(projectId, modelId, locale, fields.slice(start, start + size));
        drafted += result.proposed;
        result.errors.forEach((error) => errors.add(error));
        failedInARow = result.proposed ? 0 : failedInARow + 1;
      }
    } catch (error) {
      errors.add(extractApiError(error, t("translations.failed")));
    }
    setProgress(null);
    await refresh();
    if (drafted) {
      setStatus("draft");
      setPage(0);
    }
    setNotice({
      severity: errors.size ? (drafted ? "warning" : "error") : "success",
      text: [...(drafted || !errors.size ? [t("translations.drafted", { count: drafted })] : []), ...errors].join(" "),
    });
  }

  const busy = save.isPending || upload.isPending || progress !== null;
  const loadError = sources.error ?? saved.error;
  const statusLabel = (value: RowStatus) => t(`translations.status.${value}`);

  return (
    <Stack spacing={2} sx={{ p: 2 }}>
      <Typography variant="body2" color="text.secondary">{t("translations.intro")}</Typography>
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
        <TextField
          select size="small" label={t("translations.language")} value={locale} disabled={progress !== null}
          onChange={(e) => { setLocale(e.target.value); setPage(0); setNotice(null); }} sx={{ minWidth: 150 }}
        >
          {PREVIEW_LOCALES.map(({ code, labelKey }) => <MenuItem key={code} value={code}>{t(labelKey)}</MenuItem>)}
        </TextField>
        <Typography variant="body2" sx={{ flexGrow: 1 }}>
          {t("translations.coverage", { done: String(done), total: String(rows.length) })}
        </Typography>
        <Button size="small" disabled={download.isPending} onClick={() => download.mutate("csv")}>
          {t("translations.exportCsv")}
        </Button>
        <Button size="small" disabled={download.isPending} onClick={() => download.mutate("json")}>
          {t("translations.exportJson")}
        </Button>
        {canEdit && (
          <Button size="small" disabled={busy} onClick={() => fileInput.current?.click()}>
            {t("translations.import")}
          </Button>
        )}
        <input
          ref={fileInput} type="file" accept=".csv,.json" hidden aria-label={t("translations.import")}
          onChange={(e) => {
            const file = e.target.files?.[0];
            e.target.value = "";
            if (file) upload.mutate(file);
          }}
        />
      </Stack>
      {rows.length > 0 && (
        <LinearProgress
          variant="determinate" value={(done / rows.length) * 100}
          aria-label={t("translations.coverage", { done: String(done), total: String(rows.length) })}
        />
      )}

      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
        <TextField
          select size="small" label={t("translations.kind")} value={kind} sx={{ minWidth: 150 }}
          SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}
          onChange={(e) => { setKind(e.target.value); setPage(0); }}
        >
          <MenuItem value="">{t("translations.all")}</MenuItem>
          {KINDS.map((value) => <MenuItem key={value} value={value}>{t(`translations.kind.${value}`)}</MenuItem>)}
        </TextField>
        <TextField
          select size="small" label={t("translations.statusLabel")} value={status} sx={{ minWidth: 150 }}
          SelectProps={{ displayEmpty: true }} InputLabelProps={{ shrink: true }}
          onChange={(e) => { setStatus(e.target.value as RowStatus | ""); setPage(0); }}
        >
          <MenuItem value="">{t("translations.all")}</MenuItem>
          {STATUSES.map((value) => (
            <MenuItem key={value} value={value}>
              {`${statusLabel(value)} (${matching.filter((row) => row.status === value).length})`}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          size="small" label={t("translations.search")} value={search} sx={{ flexGrow: 1 }}
          onChange={(e) => { setSearch(e.target.value); setPage(0); }}
        />
      </Stack>

      {canEdit && (
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
          <Button
            variant="contained" size="small" disabled={busy || changed.length === 0}
            onClick={() => save.mutate(changed)}
          >
            {t("translations.saveChanges", { count: changed.length })}
          </Button>
          <Button
            variant="outlined" size="small" disabled={busy || missing.length === 0}
            onClick={() => void draftMissing()}
          >
            {t("translations.draftMissing", { count: missing.length })}
          </Button>
          <Button
            variant="outlined" size="small" disabled={busy || shownDrafts.length === 0}
            onClick={() => save.mutate(shownDrafts)}
          >
            {t("translations.acceptShown", { count: shownDrafts.length })}
          </Button>
        </Stack>
      )}
      {progress && (
        <Stack direction="row" spacing={1} alignItems="center">
          <CircularProgress size={18} />
          <Typography variant="body2" role="status">
            {t("translations.drafting", { done: String(progress.done), total: String(progress.total) })}
          </Typography>
          <Button size="small" onClick={() => { stopDraft.current = true; }}>{t("translations.stop")}</Button>
        </Stack>
      )}
      {notice && <Alert severity={notice.severity} onClose={() => setNotice(null)}>{notice.text}</Alert>}
      {loadError && <Alert severity="error">{extractApiError(loadError, t("translations.loadFailed"))}</Alert>}

      {sources.isLoading || saved.isLoading ? <CircularProgress size={24} /> : !loadError && (
        <Box>
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: "42%" }}>{t("translations.original")}</TableCell>
                  <TableCell>{t("translations.translation")}</TableCell>
                  <TableCell sx={{ width: 110 }}>{t("translations.statusLabel")}</TableCell>
                  {canEdit && <TableCell sx={{ width: 84 }} />}
                </TableRow>
              </TableHead>
              <TableBody>
                {shown.map((row) => (
                  <TableRow key={row.key}>
                    <TableCell sx={{ verticalAlign: "top" }}>
                      <Typography variant="caption" color="text.secondary" display="block">
                        {`${t(`translations.kind.${row.source.entity_type}`)} - ${t(`translations.field.${row.source.field_name}`)}`}
                      </Typography>
                      <Typography variant="body2" dir="auto" sx={{ overflowWrap: "anywhere" }}>{row.source.text}</Typography>
                    </TableCell>
                    <TableCell sx={{ verticalAlign: "top" }}>
                      <TextField
                        size="small" fullWidth multiline maxRows={8} value={row.text} disabled={!canEdit || busy}
                        onChange={(e) => setEdits((current) => ({ ...current, [row.key]: e.target.value }))}
                        inputProps={{
                          dir: localeDirection(locale), lang: locale,
                          "aria-label": t("translations.translationOf", { text: row.source.text }),
                        }}
                      />
                    </TableCell>
                    <TableCell sx={{ verticalAlign: "top" }}>
                      <Chip
                        size="small" variant="outlined"
                        color={row.changed || row.status === "draft" ? "warning" : row.status === "done" ? "success" : "default"}
                        label={row.changed ? t("translations.status.unsaved") : statusLabel(row.status)}
                      />
                    </TableCell>
                    {canEdit && (
                      <TableCell sx={{ verticalAlign: "top", whiteSpace: "nowrap" }}>
                        {row.status === "draft" && row.text.trim() && (
                          <Tooltip title={t("translations.accept")}>
                            <span>
                              <IconButton
                                size="small" disabled={busy} onClick={() => save.mutate([row])}
                                aria-label={t("translations.acceptOf", { text: row.source.text })}
                              >
                                <CheckIcon fontSize="small" />
                              </IconButton>
                            </span>
                          </Tooltip>
                        )}
                        {row.saved && (
                          <Tooltip title={t("translations.clear")}>
                            <span>
                              <IconButton
                                size="small" disabled={busy} onClick={() => save.mutate([{ ...row, text: "" }])}
                                aria-label={t("translations.clearOf", { text: row.source.text })}
                              >
                                <ClearIcon fontSize="small" />
                              </IconButton>
                            </span>
                          </Tooltip>
                        )}
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          {visible.length === 0 && (
            <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>{t("translations.none")}</Typography>
          )}
          <TablePagination
            component="div" count={visible.length} page={Math.min(page, lastPage)} rowsPerPage={rowsPerPage}
            rowsPerPageOptions={[25, 50, 100]} labelRowsPerPage={t("translations.rowsPerPage")}
            onPageChange={(_, next) => setPage(next)}
            onRowsPerPageChange={(e) => { setRowsPerPage(Number(e.target.value)); setPage(0); }}
          />
        </Box>
      )}
    </Stack>
  );
}
