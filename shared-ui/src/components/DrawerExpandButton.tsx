import { IconButton, Tooltip } from "@mui/material";
import { KeyboardDoubleArrowLeft, KeyboardDoubleArrowRight } from "@mui/icons-material";

// The one expand / retract control shared by every right-hand working drawer,
// so the icon, tooltip and placement (just before the close button) stay
// identical across the product. Each host passes its own translated labels.
export function DrawerExpandButton({
  expanded,
  onToggle,
  expandLabel,
  retractLabel,
}: {
  expanded: boolean;
  onToggle: () => void;
  expandLabel: string;
  retractLabel: string;
}) {
  return (
    <Tooltip title={expanded ? retractLabel : expandLabel}>
      <IconButton size="small" onClick={onToggle} sx={{ mr: 0.5 }}>
        {expanded ? <KeyboardDoubleArrowRight /> : <KeyboardDoubleArrowLeft />}
      </IconButton>
    </Tooltip>
  );
}
