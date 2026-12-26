import type { ReactNode } from "react";
import { Box, Chip, Tooltip } from "@mui/material";
import type { Citation } from "../types/turn";
import { useChatContext } from "../providers/ChatProvider";

interface CitationChipsProps {
  citations: Citation[];
  compact?: boolean;
  // Bug-8181 — each chip is independently checkable now (opens its OWN
  // provenance dialog), so the handler receives the citation that was
  // clicked rather than firing one shared action for every chip.
  onClick?: (citation: Citation, index: number) => void;
}

export function formatValue(value: unknown): string | null {
  return value == null ? null : String(value);
}

function chipLabel(c: Citation, index: number): ReactNode {
  const name = c.display_name || c.name;
  if (!name) return `[${index + 1}]`;
  const formatted = formatValue(c.value);
  return formatted == null ? name : <>{name}: <bdi>{formatted}</bdi></>;
}

export function CitationChips({ citations, onClick, compact = false }: CitationChipsProps) {
  const { t } = useChatContext();
  if (!citations.length) return null;

  return (
    <Box
      sx={{ display: "flex", gap: 0.5, flexWrap: "wrap", mt: 1 }}
      aria-label={t("citations.label")}
    >
      {citations.map((c, i) => {
        const label = compact
          ? `${c.display_name || c.name || `[${i + 1}]`} · ${c.kind || t("citations.source").toLowerCase()}`
          : chipLabel(c, i);
        const tooltip = c.kind
          ? `${c.kind === "measure" ? t("citations.measure") : t("citations.dimension")}: ${c.display_name || c.name || ""}`.trim()
          : t("citations.source");
        return (
          <Tooltip key={c.id ?? i} title={tooltip} arrow>
            <Chip
              label={label}
              size="small"
              onClick={onClick ? () => onClick(c, i) : undefined}
              sx={{
                fontSize: compact ? 10 : 11,
                height: compact ? 16 : 20,
                maxWidth: compact ? 240 : 320,
                cursor: onClick ? "pointer" : undefined,
                ...(compact ? { borderRadius: 1, px: 0.25 } : {}),
              }}
            />
          </Tooltip>
        );
      })}
    </Box>
  );
}
