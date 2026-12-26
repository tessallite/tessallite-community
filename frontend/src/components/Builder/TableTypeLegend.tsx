import { useState } from "react";
import { Box, Button, IconButton, Paper, Tooltip, Typography } from "@mui/material";
import CategoryOutlinedIcon from "@mui/icons-material/CategoryOutlined";
import CloseIcon from "@mui/icons-material/Close";
import { useT } from "../../i18n";
import { nodeHeader, palette } from "../../theme/tokens";
import { TABLE_TYPES, tableTypeBadge, tableTypeName } from "./tableTypeLabels";

const KEY_TO_HEADER: Record<(typeof TABLE_TYPES)[number], string> = {
  fact: "fact",
  dim_detail: "dim_detail",
  dim_aggregate: "dim_aggregate",
  calendar: "calendar",
  unclassified: "unclassified",
};

/**
 * Table-type legend beside the canvas controls. Collapsed by default to a
 * "Table types" button (redesign D12); open, one row of the five card badges
 * with their names and the zoom-out note.
 */
export default function TableTypeLegend() {
  const t = useT();
  const [open, setOpen] = useState(false);

  if (!open) {
    return (
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        startIcon={<CategoryOutlinedIcon fontSize="small" />}
        onClick={() => setOpen(true)}
        aria-expanded="false"
        data-testid="table-types-button"
        sx={{ bgcolor: "background.paper", borderColor: palette.slateBorder, color: "text.primary", textTransform: "none" }}
      >
        {t("canvas.legend.button")}
      </Button>
    );
  }

  return (
    <Paper
      variant="outlined"
      role="region"
      aria-label={t("canvas.legend.region")}
      data-testid="table-types-legend"
      sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 1.5, px: 1.5, py: 0.75, borderColor: palette.slateBorder }}
    >
      {TABLE_TYPES.map((type) => {
        const h = nodeHeader[KEY_TO_HEADER[type]];
        return (
          <Box key={type} sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
            <Box
              component="span"
              sx={{ bgcolor: h.badgeBg, color: h.badgeColor, border: 1, borderColor: h.border, fontSize: 11, fontWeight: 700, px: 0.75, py: 0.125, borderRadius: 0.5 }}
            >
              {tableTypeBadge(t, type)}
            </Box>
            <Typography variant="body2" sx={{ fontSize: 13 }}>{tableTypeName(t, type)}</Typography>
          </Box>
        );
      })}
      <Typography variant="caption" color="text.secondary" sx={{ borderInlineStart: 1, borderColor: palette.slateBorder, pl: 1.5 }}>
        {t("canvas.legend.zoomNote")}
      </Typography>
      <Tooltip title={t("canvas.legend.close")}>
        <IconButton size="small" onClick={() => setOpen(false)} aria-label={t("canvas.legend.close")}>
          <CloseIcon fontSize="small" />
        </IconButton>
      </Tooltip>
    </Paper>
  );
}
