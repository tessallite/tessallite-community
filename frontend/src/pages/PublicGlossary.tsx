/**
 * PublicGlossary — Phase 4 of the semantic-layer plan.
 *
 * A read-only HTML page served by the same frontend nginx, reachable
 * via a tokenized URL (no login). Modellers share the link with their
 * non-technical co-workers; recipients can browse the glossary, search
 * client-side, and download CSV / XLSX without ever logging into the
 * Tessallite UI.
 */
import { useEffect, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Container,
  Divider,
  MenuItem,
  Paper,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import DownloadIcon from "@mui/icons-material/Download";
import SearchIcon from "@mui/icons-material/Search";
import axios from "axios";

// Bug-7957: the public payload contains ONLY what this page renders.
// No internal object IDs (model.id, attachment target_id) are included.
interface GlossaryEntry {
  term: string;
  definition: string;
  context_notes: string | null;
  synonyms: string[];
  version: number;
  updated_at: string;
  ai_assisted: boolean;
}
interface GlossaryPayload {
  model: {
    slug: string;
    display_name: string | null;
    description: string | null;
  };
  // Languages the entries are translated into.
  locales: string[];
  entries: GlossaryEntry[];
}

import { modelServiceBaseUrl } from "../api/apiBase";
import { useT } from "../i18n";
import { formatDate } from "../i18n/dates";
import { useBuilderStore } from "../store/builderStore";

const API_BASE = modelServiceBaseUrl();

export default function PublicGlossary() {
  const t = useT();
  const { token } = useParams<{ token: string }>();
  const [data, setData] = useState<GlossaryPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  // The reader's language first. The server keeps the original text where it has no translation.
  const displayLocale = useBuilderStore((s) => s.displayLocale);
  const [locale, setLocale] = useState(() => (displayLocale ?? navigator.language).split("-")[0]);

  useEffect(() => {
    if (!token) return;
    // A slow answer for the previous language must not replace the chosen one.
    const request = new AbortController();
    setLoading(true);
    axios
      .get<GlossaryPayload>(`${API_BASE}/api/v1/glossary/public/${encodeURIComponent(token)}`, {
        params: { locale }, signal: request.signal,
      })
      .then((r) => {
        if (request.signal.aborted) return;
        setData(r.data);
        setError(null);
      })
      .catch((err) => {
        if (request.signal.aborted) return;
        // Bug-7964: map HTTP failure modes to i18n keys instead of
        // echoing backend error detail (English server wording on a
        // public page). 404 = invalid/expired/revoked link; anything
        // else = generic server error.
        const status = err?.response?.status;
        if (status === 404) {
          setError(t("publicGlossary.invalidLink"));
        } else {
          setError(t("publicGlossary.loadError"));
        }
      })
      .finally(() => {
        if (!request.signal.aborted) setLoading(false);
      });
    return () => request.abort();
  }, [token, t, locale]);

  const filtered = useMemo(() => {
    if (!data) return [];
    const q = search.trim().toLowerCase();
    if (!q) return data.entries;
    return data.entries.filter((e) => {
      if (e.term.toLowerCase().includes(q)) return true;
      if (e.definition.toLowerCase().includes(q)) return true;
      if ((e.context_notes ?? "").toLowerCase().includes(q)) return true;
      if (e.synonyms.some((s) => s.toLowerCase().includes(q))) return true;
      return false;
    });
  }, [data, search]);

  if (loading && !data) {
    return (
      <Box display="flex" justifyContent="center" alignItems="center" minHeight="60vh">
        <CircularProgress />
      </Box>
    );
  }

  if (error) {
    return (
      <Container maxWidth="md" sx={{ py: 8 }}>
        <Alert severity="error">{error}</Alert>
      </Container>
    );
  }

  if (!data) {
    return null;
  }

  function downloadUrl(format: "csv" | "xlsx" | "pdf"): string {
    return `${API_BASE}/api/v1/glossary/public/${encodeURIComponent(token!)}/download.${format}?locale=${encodeURIComponent(locale)}`;
  }

  return (
    <Box sx={{ bgcolor: "grey.50", minHeight: "100vh", py: 4 }}>
      <Container maxWidth="md">
        <Paper sx={{ p: 3, mb: 2 }} elevation={1}>
          <Typography variant="overline" color="text.secondary">
            {t("publicGlossary.brand")}
          </Typography>
          <Typography variant="h4" fontWeight={700} gutterBottom>
            {data.model.display_name || data.model.slug}
          </Typography>
          {data.model.description && (
            <Typography variant="body2" color="text.secondary" gutterBottom>
              <bdi>{data.model.description}</bdi>
            </Typography>
          )}
          <Box display="flex" gap={1} mt={2} flexWrap="wrap">
            {data.locales.length > 0 && (
              <TextField
                select
                size="small"
                label={t("publicGlossary.language")}
                value={data.locales.includes(locale) ? locale : ""}
                onChange={(e) => setLocale(e.target.value)}
                SelectProps={{ displayEmpty: true }}
                InputLabelProps={{ shrink: true }}
                sx={{ minWidth: 170 }}
              >
                <MenuItem value="">{t("publicGlossary.originalLanguage")}</MenuItem>
                {data.locales.map((code) => <MenuItem key={code} value={code}>{t(`i18n.${code}`)}</MenuItem>)}
              </TextField>
            )}
            <Button
              variant="outlined"
              size="small"
              startIcon={<DownloadIcon />}
              href={downloadUrl("csv")}
            >
              {t("publicGlossary.downloadCsv")}
            </Button>
            <Button
              variant="outlined"
              size="small"
              startIcon={<DownloadIcon />}
              href={downloadUrl("xlsx")}
            >
              {t("publicGlossary.downloadExcel")}
            </Button>
            <Button
              variant="outlined"
              size="small"
              startIcon={<DownloadIcon />}
              href={downloadUrl("pdf")}
            >
              {t("publicGlossary.downloadPdf")}
            </Button>
          </Box>
        </Paper>

        <Paper sx={{ p: 2, mb: 2 }} elevation={1}>
          <TextField
            fullWidth
            size="small"
            placeholder={t("publicGlossary.searchPlaceholder")}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            InputProps={{ startAdornment: <SearchIcon sx={{ mr: 1, color: "text.secondary" }} /> }}
          />
          <Typography variant="caption" color="text.secondary" mt={0.5} display="block">
            {t("publicGlossary.entryCount", {
              count: data.entries.length,
              visible: String(filtered.length),
              total: String(data.entries.length),
            })}
          </Typography>
        </Paper>

        <Stack spacing={1.5}>
          {filtered.map((entry) => (
            <Paper key={`${entry.term}-${entry.version}`} sx={{ p: 2 }} elevation={1}>
              <Typography variant="h6" fontWeight={700} dir="auto">
                {entry.term}
              </Typography>
              <Typography variant="body2" color="text.primary" sx={{ mt: 0.5 }} dir="auto">
                {entry.definition}
              </Typography>
              {entry.ai_assisted && (
                <Typography variant="caption" color="text.secondary" display="block">
                  {t("publicGlossary.aiProvenance")}
                </Typography>
              )}
              {entry.context_notes && (
                <>
                  <Divider sx={{ my: 1 }} />
                  <Typography variant="caption" color="text.secondary" fontStyle="italic">
                    {entry.context_notes}
                  </Typography>
                </>
              )}
              {entry.synonyms.length > 0 && (
                <Box mt={1} display="flex" gap={0.5} flexWrap="wrap">
                  {entry.synonyms.map((s) => (
                    <Chip key={s} label={s} size="small" variant="outlined" />
                  ))}
                </Box>
              )}
              <Typography variant="caption" color="text.disabled" display="block" mt={1}>
                {t("publicGlossary.versionUpdated", { version: String(entry.version), date: formatDate(entry.updated_at) })}
              </Typography>
            </Paper>
          ))}
          {filtered.length === 0 && (
            <Typography variant="body2" color="text.secondary" textAlign="center" sx={{ py: 4 }}>
              {t("publicGlossary.noResults")}
            </Typography>
          )}
        </Stack>
      </Container>
    </Box>
  );
}
