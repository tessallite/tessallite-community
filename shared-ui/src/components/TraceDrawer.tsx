import { useEffect, useState } from "react";
import {
  Box,
  Chip,
  Divider,
  Drawer,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { Close, InfoOutlined } from "@mui/icons-material";
import type { TurnResponse } from "../types/turn";
import type { TraceVisibility } from "../types/config";
import { useChatContext } from "../providers/ChatProvider";
import { formatThoughtText } from "../utils/thoughtText";
import { DrawerExpandButton } from "./DrawerExpandButton";
import { routeLabel, routeReason, routeStyle } from "../utils/routePresentation";

function citedNames(turn: TurnResponse, kind: "measure" | "dimension"): string {
  const fields = new Map<string, NonNullable<TurnResponse["citations"]>[number]>();
  for (const citation of turn.citations ?? []) {
    if (citation.kind === kind) fields.set(citation.kind + ":" + citation.id, citation);
  }

  const citations = [...fields.values()];
  const displayCounts = new Map<string, number>();
  for (const citation of citations) {
    const label = citation.display_name || citation.name;
    displayCounts.set(label, (displayCounts.get(label) ?? 0) + 1);
  }

  return citations.map((citation) => {
    const label = citation.display_name || citation.name;
    if ((displayCounts.get(label) ?? 0) < 2) return label;
    const identity = citation.name && citation.name !== label ? citation.name : citation.id;
    return label + " (" + identity + ")";
  }).join(", ");
}

export function TraceDrawer({
  open,
  onClose,
  turn,
  visibility,
}: {
  open: boolean;
  onClose: () => void;
  turn: TurnResponse | null;
  visibility: TraceVisibility;
}) {
  const { t } = useChatContext();
  const [expanded, setExpanded] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  // Transient drawer state belongs to one open viewing of one trace.
  useEffect(() => {
    if (!open || !turn) setInfoOpen(false);
    if (open) setExpanded(false);
  }, [open, turn?.id]);
  if (!turn) return null;

  const sq = turn.semantic_query as
    | { executed_sql?: string; measures?: string[]; dimensions?: string[] }
    | null;
  const measures = citedNames(turn, "measure");
  const dimensions = citedNames(turn, "dimension");
  const hasSummary =
    Boolean(turn.route) || Boolean(measures) || Boolean(dimensions) || turn.latency_ms != null;

  return (
    // Standard Tessallite drawer chrome: above the host's top bar, full height,
    // a header with title, information, expand/retract and close, and a body
    // that scrolls on its own.
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      sx={{ zIndex: (theme) => theme.zIndex.drawer + 2 }}
      PaperProps={{ sx: { width: expanded ? "100%" : "min(820px, 100vw)" } }}
    >
      <Box sx={{ width: "100%", height: "100%", display: "flex", flexDirection: "column" }}>
        <Box
          sx={{
            px: 2,
            py: 1.5,
            borderBottom: 1,
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
          }}
        >
          <Typography variant="h6" fontWeight={700} flexGrow={1}>
            {t("trace.answerTrace")}
          </Typography>
          {/* Opens on hover, keyboard focus, and click or tap (touch has no hover);
              closes when the pointer or focus leaves, or on Escape. */}
          <Tooltip
            title={t("trace.info")}
            describeChild
            open={infoOpen}
            onOpen={() => setInfoOpen(true)}
            onClose={() => setInfoOpen(false)}
          >
            <IconButton
              size="small"
              aria-label={t("trace.infoLabel")}
              onClick={() => setInfoOpen(true)}
              sx={{ mr: 0.5 }}
            >
              <InfoOutlined fontSize="small" />
            </IconButton>
          </Tooltip>
          <DrawerExpandButton
            expanded={expanded}
            onToggle={() => setExpanded((value) => !value)}
            expandLabel={t("trace.expand")}
            retractLabel={t("trace.retract")}
          />
          <IconButton size="small" onClick={onClose} aria-label={t("trace.close")}>
            <Close />
          </IconButton>
        </Box>

        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          {hasSummary && (
            <>
              <Typography variant="overline">{t("trace.summary")}</Typography>
              <Stack spacing={0.5} sx={{ mb: 2 }}>
                {turn.route && (
                  <Typography variant="body2">
                    {t("trace.servedFrom", { source: routeLabel(turn.route, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts) })}
                  </Typography>
                )}
                {turn.route && (
                  <Typography variant="body2" sx={{ whiteSpace: "pre-line" }}>
                    {routeReason(turn.route, turn.result_meta?.route_reason, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts)}
                  </Typography>
                )}
                {measures && (
                  <Typography variant="body2">
                    {t("trace.measuresUsed", { names: measures })}
                  </Typography>
                )}
                {dimensions && (
                  <Typography variant="body2">
                    {t("trace.dimensionsUsed", { names: dimensions })}
                  </Typography>
                )}
                {turn.latency_ms != null && (
                  <Typography variant="body2">
                    {t("trace.timeTaken", { ms: String(turn.latency_ms) })}
                  </Typography>
                )}
              </Stack>
              <Divider sx={{ mb: 2 }} />
            </>
          )}

          <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 2 }}>
            {turn.route && (
              <Chip
                size="small"
                label={t("trace.routeWithValue", { route: routeLabel(turn.route, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts) })}
                sx={{ ...routeStyle(turn.route) }}
              />
            )}
            {turn.latency_ms != null && (
              <Chip
                size="small"
                label={t("trace.latencyMs", { ms: String(turn.latency_ms) })}
              />
            )}
            {visibility.showSemanticQuery && turn.shape_id && (
              <Chip
                size="small"
                label={t("trace.shapeWithValue", { shape: turn.shape_id })}
              />
            )}
            {typeof (turn.llm_plan as Record<string, unknown>)?.["tool"] ===
              "string" && (
              <Chip
                size="small"
                label={t("trace.toolWithValue", {
                  tool: String(
                    (turn.llm_plan as Record<string, unknown>)["tool"],
                  ),
                })}
              />
            )}
          </Stack>

          {visibility.showThoughtProcess && turn.thought_summary && (
            <>
              <Typography variant="overline">
                {t("trace.howIThought")}
              </Typography>
              <Typography
                variant="body2"
                sx={{ whiteSpace: "pre-wrap", mb: 2 }}
              >
                {formatThoughtText(turn.thought_summary)}
              </Typography>
              <Divider sx={{ mb: 2 }} />
            </>
          )}

          {visibility.showSemanticQuery && sq && (
            <>
              <Typography variant="overline">
                {t("trace.semanticQuery")}
              </Typography>
              <Box
                component="pre"
                sx={{
                  bgcolor: "background.default",
                  border: 1,
                  borderColor: "divider",
                  p: 1,
                  fontSize: 12,
                  overflowX: "auto",
                  whiteSpace: "pre-wrap",
                  mb: 2,
                }}
              >
                {JSON.stringify(turn.semantic_query, null, 2)}
              </Box>
              <Divider sx={{ mb: 2 }} />
            </>
          )}

          {visibility.showPhysicalQuery && turn.routed_sql && (
            <>
              <Typography variant="overline">
                {t("trace.physicalQuery")}
              </Typography>
              <Box
                component="pre"
                sx={{
                  bgcolor: "background.default",
                  border: 1,
                  borderColor: "divider",
                  p: 1,
                  fontSize: 12,
                  overflowX: "auto",
                  whiteSpace: "pre-wrap",
                }}
              >
                {turn.routed_sql}
              </Box>
            </>
          )}
        </Box>
      </Box>
    </Drawer>
  );
}
