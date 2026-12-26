import { useState } from "react";
import {
  Box,
  CircularProgress,
  Collapse,
  IconButton,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { ExpandMore, ExpandLess, VerifiedOutlined } from "@mui/icons-material";
import type { TurnResponse } from "../types/turn";
import { useChatContext } from "../providers/ChatProvider";

const WARN_VERDICT = {
  dot: "warning.main",
  border: "warning.200",
  key: "judge.concerned",
};

const VERDICT_META: Record<string, typeof WARN_VERDICT> = {
  pass: {
    dot: "success.main",
    border: "success.200",
    key: "judge.approves",
  },
  warn: WARN_VERDICT,
  fail: {
    dot: "error.main",
    border: "error.200",
    key: "judge.didNotApprove",
  },
  unknown: {
    dot: "grey.500",
    border: "grey.300",
    key: "judge.unavailable",
  },
};

export function verdictMeta(verdict: string) {
  return VERDICT_META[verdict] ?? WARN_VERDICT;
}

export function JudgeVerdictStrip({
  turn,
  compact = false,
}: {
  turn: TurnResponse;
  compact?: boolean;
}) {
  const { t } = useChatContext();
  const [open, setOpen] = useState(false);
  const [compactAnchor, setCompactAnchor] = useState<HTMLElement | null>(null);
  const pending = turn.judge_pending && !turn.judge_verdict;
  const verdict = turn.judge_verdict;
  if (!pending && !verdict) return null;

  if (compact && pending) {
    return (
      <Tooltip title={t("judge.evaluating")}>
        <Box
          component="span"
          role="status"
          aria-label={t("judge.evaluating")}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            width: 26,
            height: 24,
          }}
        >
          <CircularProgress size={12} />
        </Box>
      </Tooltip>
    );
  }

  if (pending) {
    return (
      <Box
        sx={{
          mt: 1,
          px: 1.25,
          py: 0.75,
          display: "flex",
          alignItems: "center",
          gap: 1,
          fontSize: 12,
          color: "text.secondary",
          bgcolor: "grey.50",
          borderRadius: 1,
          border: 1,
          borderColor: "divider",
        }}
      >
        <CircularProgress size={12} />
        {t("judge.evaluating")}
      </Box>
    );
  }

  const meta = verdictMeta(verdict!);
  const metrics = turn.judge_metrics;
  const hasDetails =
    (metrics && Object.keys(metrics).length > 0) ||
    Boolean(turn.judge_reasoning);

  if (compact) {
    const metricSummary = metrics
      ? Object.entries(metrics).map(([key, value]) => `${key} ${value}`)
      : [];
    const tooltip = [t(meta.key), ...metricSummary].join(" · ");
    const color =
      verdict === "pass"
        ? "#2e7d32"
        : verdict === "fail"
          ? "#d32f2f"
          : verdict === "warn"
            ? "#A67C00"
            : "#616161";
    const background =
      verdict === "pass"
        ? "rgba(46,125,50,.1)"
        : verdict === "fail"
          ? "rgba(211,47,47,.1)"
          : "rgba(164,124,0,.1)";

    return (
      <Box sx={{ display: "inline-flex", flexDirection: "column", alignItems: "center" }}>
        <Tooltip title={tooltip}>
          <IconButton
            size="small"
            aria-label={tooltip}
            aria-expanded={hasDetails ? Boolean(compactAnchor) : undefined}
            onClick={(event) =>
              hasDetails &&
              setCompactAnchor((current) => (current ? null : event.currentTarget))
            }
            sx={{
              width: 26,
              height: 24,
              p: 0,
              borderRadius: 0.5,
              color,
              bgcolor: background,
            }}
          >
            <VerifiedOutlined sx={{ fontSize: 15 }} />
          </IconButton>
        </Tooltip>
        {hasDetails && (
          <Popover
            open={Boolean(compactAnchor)}
            anchorEl={compactAnchor}
            onClose={() => setCompactAnchor(null)}
            anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
            transformOrigin={{ vertical: "top", horizontal: "center" }}
          >
            <Box sx={{ px: 1, py: 0.75, minWidth: 180, maxWidth: 280 }}>
              {metrics && Object.keys(metrics).length > 0 && (
                <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", mb: 0.5 }}>
                  {Object.entries(metrics).map(([k, v]) => (
                    <Typography key={k} component="span" sx={{ fontSize: 10, color: "text.secondary" }}>
                      {k.replace(/_/g, " ")}: {v}
                    </Typography>
                  ))}
                </Box>
              )}
              {turn.judge_reasoning && (
                <Typography sx={{ fontSize: 10, color: "text.secondary" }}>
                  {turn.judge_reasoning}
                </Typography>
              )}
            </Box>
          </Popover>
        )}
      </Box>
    );
  }

  return (
    <Box
      sx={{
        mt: 1,
        borderRadius: 1,
        border: 1,
        borderColor: meta.border,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 1.25,
          py: 0.75,
          cursor: hasDetails ? "pointer" : "default",
        }}
        onClick={() => hasDetails && setOpen((v) => !v)}
      >
        {hasDetails && (
          <IconButton size="small" sx={{ p: 0 }} aria-expanded={open} aria-label={t(meta.key)}>
            {open ? (
              <ExpandLess fontSize="small" />
            ) : (
              <ExpandMore fontSize="small" />
            )}
          </IconButton>
        )}
        <Box
          sx={{
            width: 8,
            height: 8,
            borderRadius: "50%",
            bgcolor: meta.dot,
            flexShrink: 0,
          }}
        />
        <Typography
          sx={{ fontSize: 12, fontWeight: 500, color: "text.primary" }}
        >
          {t(meta.key)}
        </Typography>
      </Stack>
      {hasDetails && (
        <Collapse in={open} timeout="auto" unmountOnExit>
          <Box sx={{ px: 1.75, pb: 1 }}>
            {metrics && Object.keys(metrics).length > 0 && (
              <Box
                sx={{
                  display: "flex",
                  gap: 1.5,
                  flexWrap: "wrap",
                  mb: 0.5,
                }}
              >
                {Object.entries(metrics).map(([k, v]) => (
                  <Typography
                    key={k}
                    component="span"
                    sx={{ fontSize: 11, color: "text.secondary" }}
                  >
                    {k.replace(/_/g, " ")}: {v}
                  </Typography>
                ))}
              </Box>
            )}
            {turn.judge_reasoning && (
              <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                {turn.judge_reasoning}
              </Typography>
            )}
          </Box>
        </Collapse>
      )}
    </Box>
  );
}
