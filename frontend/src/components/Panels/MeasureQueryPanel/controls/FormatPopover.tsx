import { useEffect, useRef, useState } from "react";
import { useT } from "../../../../i18n";
import {
  IconButton,
  MenuItem,
  MenuList,
  Paper,
  Popover,
  Tooltip,
  Typography,
} from "@mui/material";
import SettingsIcon from "@mui/icons-material/Settings";
import CheckIcon from "@mui/icons-material/Check";
import {
  MEASURE_FORMAT_LABELS,
  MEASURE_FORMAT_TOKENS,
} from "../../../../api/measureFormat";
import type { MeasureFormatToken } from "../../../../api/types";

type Props = {
  format: string | null;
  onChange: (format: MeasureFormatToken | null) => void;
  disabledReason?: string;
  contextKey?: string;
};

export default function FormatPopover({ format: currentFormat, onChange, disabledReason, contextKey }: Props) {
  const t = useT();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const openedContext = useRef(contextKey);
  const current = useRef({disabledReason, contextKey});
  current.current = {disabledReason, contextKey};
  useEffect(() => setAnchor(null), [contextKey, disabledReason]);

  function pick(token: MeasureFormatToken | null) {
    if (current.current.disabledReason || openedContext.current !== current.current.contextKey) return;
    onChange(token);
    setAnchor(null);
  }

  return (
    <>
      <Tooltip title={disabledReason || t("formatPopover.tooltipTitle")}>
        <span>
          <IconButton
            size="small"
            aria-label={t("formatPopover.ariaLabel")}
            onClick={(e) => { openedContext.current = contextKey; setAnchor(e.currentTarget); }}
            disabled={!!disabledReason}
          >
            <SettingsIcon fontSize="small" />
          </IconButton>
        </span>
      </Tooltip>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      >
        <Paper sx={{ minWidth: 220 }}>
          <Typography
            variant="caption"
            sx={{ px: 2, pt: 1, color: "text.secondary" }}
          >
            {t("formatPopover.label")}
          </Typography>
          <MenuList dense>
            <MenuItem onClick={() => pick(null)} disabled={!!disabledReason} selected={currentFormat === null}>
              {currentFormat === null && (
                <CheckIcon fontSize="inherit" sx={{ mr: 1 }} />
              )}
              <em>{t("formatPopover.noneRaw")}</em>
            </MenuItem>
            {MEASURE_FORMAT_TOKENS.map((tok) => (
              <MenuItem
                key={tok}
                onClick={() => pick(tok)}
                disabled={!!disabledReason}
                selected={currentFormat === tok}
              >
                {currentFormat === tok && (
                  <CheckIcon fontSize="inherit" sx={{ mr: 1 }} />
                )}
                {t(MEASURE_FORMAT_LABELS[tok])}
              </MenuItem>
            ))}
          </MenuList>
        </Paper>
      </Popover>
    </>
  );
}
