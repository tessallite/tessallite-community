import {
  Box,
  Button,
  Chip,
  Dialog,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { Close, Visibility } from "@mui/icons-material";
import type { Citation } from "../types/turn";
import { useChatContext } from "../providers/ChatProvider";
import { routeLabel, routeReason, routeStyle } from "../utils/routePresentation";
import { formatValue } from "./CitationChips";

function CitationFreshness({ citation }: { citation: Citation }) {
  const { t } = useChatContext();
  const { freshness } = citation;
  const cached = citation.cache_status === "cache_hit";
  const updates = freshness?.source_invalidations?.length ? freshness.source_invalidations
    : freshness?.source_invalidated_at ? [{
      invalidated_at: freshness.source_invalidated_at, last_refreshed_at: freshness.last_refreshed_at,
    }] : [];
  const lines: string[] = [];
  if (cached && !citation.route_type) lines.push(t("citations.provenance.cached"));
  else if (citation.cached_parts && !citation.route_type) lines.push(t("citations.provenance.cachedParts"));
  if (freshness?.is_stale) lines.push(t("citations.provenance.stale"));
  else if (!cached && freshness?.is_live) lines.push(t("citations.provenance.live"));
  for (const update of updates) {
    lines.push(t("citations.provenance.updated", { time: update.invalidated_at }));
    if (update.last_refreshed_at) {
      lines.push(t("citations.provenance.refreshed", { time: update.last_refreshed_at }));
    }
  }
  if (!updates.length && freshness?.last_refreshed_at) {
    lines.push(t("citations.provenance.refreshed", { time: freshness.last_refreshed_at }));
  }
  if (freshness?.oldest_working_table_published_at) {
    lines.push(t("citations.provenance.published", { time: freshness.oldest_working_table_published_at }));
  }
  if (freshness?.latest_refresh_failed) lines.push(t("citations.provenance.failed"));
  return lines.length ? (
    <Box>{lines.map((line, index) => <Typography key={index} variant="body2">{line}</Typography>)}</Box>
  ) : null;
}

export interface CitationProvenanceDialogProps {
  citation: Citation | null;
  routeReasonText?: string;
  open: boolean;
  onClose: () => void;
  // Optional secondary diagnostics action (F-104-04's "optional separate
  // diagnostics action"): opens the existing generic trace drawer for the
  // whole turn. Omitted entirely when the host does not wire trace viewing
  // (e.g. conversational-client today), matching the existing opt-in pattern
  // AssistantTurn already uses for onOpenTrace elsewhere in this file tree.
  onOpenTrace?: () => void;
}

/**
 * Bug-8181 (checkable citations) — clicking a citation chip previously opened
 * the same generic technical trace drawer for every chip, regardless of
 * which one was clicked (F-104-04: "citation chips are not directly
 * checkable citations" — a user cannot verify a metric's definition, route,
 * or exact supporting slice from a semantic label alone). This dialog is the
 * consumer-facing provenance view for ONE citation: its business definition,
 * the value, the route that served it, and the filter/grain slice that
 * produced it — with technical trace inspection as an optional secondary
 * action, not the only action.
 */
export function CitationProvenanceDialog({
  citation,
  routeReasonText,
  open,
  onClose,
  onOpenTrace,
}: CitationProvenanceDialogProps) {
  const { t } = useChatContext();
  if (!citation) return null;

  const kindLabel =
    citation.kind === "measure" ? t("citations.measure") : t("citations.dimension");
  const formattedValue = formatValue(citation.value);

  return (
    <Dialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle
        sx={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}
      >
        <Box>
          <Typography variant="subtitle1" component="div">
            {t("citations.provenance.title")}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {kindLabel}: {citation.display_name || citation.name}
          </Typography>
        </Box>
        <IconButton onClick={onClose} aria-label={t("renderedOutput.closeAria")} size="small">
          <Close fontSize="small" />
        </IconButton>
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ mt: 0.5 }}>
          {formattedValue != null && (
            <Box>
              <Typography variant="caption" color="text.secondary" fontWeight={650}>
                {t("citations.provenance.valueLabel")}
              </Typography>
              <Typography variant="h6" component="div">
                <bdi>{formattedValue}</bdi>
              </Typography>
            </Box>
          )}

          <Box>
            <Typography variant="caption" color="text.secondary" fontWeight={650}>
              {t("citations.provenance.definitionLabel")}
            </Typography>
            <Typography variant="body2" sx={{ mt: 0.25, whiteSpace: "pre-wrap" }}>
              <bdi>{citation.definition || t("citations.provenance.noDefinition")}</bdi>
            </Typography>
          </Box>

          <Box>
            <Typography variant="caption" color="text.secondary" fontWeight={650}>
              {t("citations.provenance.filterGrainLabel")}
            </Typography>
            <Typography variant="body2" sx={{ mt: 0.25, whiteSpace: "pre-wrap" }}>
              {citation.filter_grain || t("citations.provenance.noQuestionFilters")}
            </Typography>
          </Box>

          {citation.narrowed_by_row_security && (
            <Typography variant="body2">{t("badges.rowSecurityNarrowed")}</Typography>
          )}
          {citation.persona_defaults_applied && (
            <Typography variant="body2">{t("citations.provenance.personaDefaults")}</Typography>
          )}
          <CitationFreshness citation={citation} />

          {citation.route_type && (
            <Box>
              <Chip
                size="small"
                sx={{ ...routeStyle(citation.route_type) }}
                label={t("trace.routeWithValue", { route: routeLabel(citation.route_type, t, citation.cache_status, citation.cached_parts) })}
              />
              {(routeReasonText || citation.cache_status === "cache_hit" || citation.cached_parts) && (
                <Typography variant="body2">
                  {routeReason(citation.route_type, routeReasonText, t, citation.cache_status, citation.cached_parts)}
                </Typography>
              )}
            </Box>
          )}

          {onOpenTrace && (
            <Box>
              <Button
                size="small"
                variant="text"
                startIcon={<Visibility fontSize="small" />}
                onClick={onOpenTrace}
                sx={{ textTransform: "none", minWidth: 0, px: 1, py: 0.25 }}
              >
                {t("turn.viewTrace")}
              </Button>
            </Box>
          )}
        </Stack>
      </DialogContent>
    </Dialog>
  );
}
