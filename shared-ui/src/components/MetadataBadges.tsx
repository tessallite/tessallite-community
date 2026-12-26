import { Box, Chip, Tooltip } from "@mui/material";
import type { TurnResponse } from "../types/turn";
import { useChatContext } from "../providers/ChatProvider";
import { verdictMeta } from "./JudgeVerdictStrip";
import { routeLabel, routeReason, routeStyle } from "../utils/routePresentation";

interface MetadataBadgesProps {
  turn: TurnResponse;
  compact?: boolean;
}

export function MetadataBadges({ turn, compact = false }: MetadataBadgesProps) {
  const { t } = useChatContext();
  const count = turn.query_result_rows;
  const hasRowCount = typeof count === "number" && count >= 0;
  const rowLabel = hasRowCount
    ? t("badges.rows", { count, displayCount: count.toLocaleString() })
    : null;
  // Owner decision Phase 3 Q5: say when row security narrowed the answer.
  const narrowed = turn.result_meta?.narrowed_by_row_security === true;
  const hasAny =
    turn.latency_ms || turn.route || turn.judge_verdict || turn.status || hasRowCount || narrowed;
  if (!hasAny) return null;

  const statusColors: Record<
    string,
    "success" | "warning" | "error" | "info" | "default"
  > = {
    ok: "success",
    refused: "warning",
    clarify: "info",
    error: "error",
    judge_blocked: "error",
  };

  function statusLabel() {
    switch (turn.status) {
      case "ok": return t("badges.completed");
      case "refused":
      case "judge_blocked": return t("badges.blocked");
      case "judge_pending": return t("judge.evaluating");
      case "streaming": return t("badges.streaming");
      case "cancelled": return t("badges.cancelled");
      case "clarify": return t("badges.clarify");
      case "error": return t("badges.error");
      default: return t("badges.unknown");
    }
  }

  if (compact) {
    const statusColor =
      turn.status === "ok"
        ? "#2e7d32"
        : turn.status === "error" || turn.status === "judge_blocked"
          ? "#B33A3A"
          : "#A67C00";
    const routeColor = routeStyle(turn.route);

    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          minHeight: 24,
          px: 1,
          py: 0.5,
          borderBottom: 1,
          borderColor: "divider",
          color: "text.secondary",
          fontSize: 10,
          lineHeight: 1.2,
          whiteSpace: "nowrap",
          overflow: "hidden",
        }}
      >
        {turn.status && (
          <Box component="span" sx={{ color: statusColor, fontWeight: 600 }}>
            ● {statusLabel()}
          </Box>
        )}
        {turn.latency_ms != null && (
          <Box component="span">
            {t("badges.seconds", {
              seconds: (turn.latency_ms / 1000).toFixed(1),
            })}
          </Box>
        )}
        {turn.route && (
          <Tooltip describeChild title={routeReason(turn.route, turn.result_meta?.route_reason, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts)}>
            <Box
              component="span"
              tabIndex={0}
              sx={{
                px: 0.5,
                py: 0.125,
                borderRadius: 0.75,
                fontWeight: 600,
                textTransform: "uppercase",
                ...routeColor,
              }}
            >
              {routeLabel(turn.route, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts)}
            </Box>
          </Tooltip>
        )}
        {hasRowCount && (
          <Box component="span">
            {rowLabel}
          </Box>
        )}
        {narrowed && <Box component="span">{t("badges.rowSecurityNarrowed")}</Box>}
        {turn.provider && (
          <Box component="span" sx={{ ml: "auto", overflow: "hidden", textOverflow: "ellipsis" }}>
            {turn.provider}
          </Box>
        )}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        gap: 0.5,
        mb: 1,
        flexWrap: "wrap",
        alignItems: "center",
      }}
    >
      {turn.status && (
        <Chip
          label={statusLabel()}
          size="small"
          color={statusColors[turn.status] || "default"}
          variant="outlined"
          sx={{ fontSize: 11, height: 20 }}
        />
      )}
      {turn.latency_ms != null && (
        <Chip
          label={t("badges.seconds", {
            seconds: (turn.latency_ms / 1000).toFixed(1),
          })}
          size="small"
          variant="outlined"
          sx={{ fontSize: 11, height: 20 }}
        />
      )}
      {turn.route && (
        <Tooltip describeChild title={routeReason(turn.route, turn.result_meta?.route_reason, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts)}>
          <Chip
            tabIndex={0}
            label={routeLabel(turn.route, t, turn.result_meta?.cache_status, turn.result_meta?.cached_parts)}
            size="small"
            sx={{ fontSize: 11, height: 20, ...routeStyle(turn.route) }}
          />
        </Tooltip>
      )}
      {turn.judge_verdict && (
        <Chip
          label={t("badges.judge", { verdict: t(verdictMeta(turn.judge_verdict).key) })}
          size="small"
          variant="outlined"
          sx={{ fontSize: 11, height: 20 }}
        />
      )}
      {hasRowCount && (
        <Chip
          label={rowLabel}
          size="small"
          variant="outlined"
          sx={{ fontSize: 11, height: 20 }}
        />
      )}
      {narrowed && (
        <Chip
          label={t("badges.rowSecurityNarrowed")}
          size="small"
          variant="outlined"
          sx={{ fontSize: 11, height: 20 }}
        />
      )}
    </Box>
  );
}
