import { useState } from "react";
import { safeLocalGet, safeLocalSet } from "../../utils/safeLocalStorage";
import {
  Box,
  ButtonBase,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import ChevronLeftIcon from "@mui/icons-material/ChevronLeft";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import { useBuilderStore, type PanelId } from "../../store/builderStore";
import { useT } from "../../i18n";
import { palette, ui } from "../../theme/tokens";
import { isToolVisible, PINNED_TOOLS, RAIL_ENTRIES, type ToolAccess, type ToolDef, type ToolGroupDef } from "./toolbeltConfig";

const STORAGE_KEY = "builder.toolbelt.expanded";
const EXPANDED_WIDTH = 200;
const COLLAPSED_WIDTH = 48;
const ROW_HEIGHT = 34;

// Bug-9537: the vertical scrollbar must not overlap the icons in the
// collapsed 48px belt. Hidden by default (zero-width -> no overlay at all),
// revealed while the mouse hovers over the toolbelt. Only the scrollbar's
// VISIBILITY is hover-gated; the scroll path itself stays enabled
// unconditionally (Bug-7407), so wheel/touch scrolling always works and a
// short viewport can never make tools unreachable.
export const TOOLBELT_SCROLL_SX = {
  display: "flex",
  flexDirection: "column",
  gap: 0.25,
  overflowY: "auto",
  flexGrow: 1,
  minHeight: 0,
  pb: 0.5,
  // Firefox: no scrollbar until hover.
  scrollbarWidth: "none",
  scrollbarColor: "transparent transparent",
  // Chromium/WebKit: zero-width track until hover.
  "&::-webkit-scrollbar": {
    width: 0,
  },
  "&::-webkit-scrollbar-thumb": {
    backgroundColor: "rgba(0,0,0,0.18)",
    borderRadius: 3,
  },
  "&:hover": {
    scrollbarWidth: "thin",
    scrollbarColor: "rgba(0,0,0,0.3) transparent",
  },
  "&:hover::-webkit-scrollbar": {
    width: 5,
  },
  "&:hover::-webkit-scrollbar-thumb": {
    backgroundColor: "rgba(0,0,0,0.3)",
  },
};

export default function Toolbelt(access: ToolAccess) {
  const activePanel       = useBuilderStore((s) => s.activePanel);
  const handleClick       = useBuilderStore((s) => s.activateTool);
  const isConnectingMode  = useBuilderStore((s) => s.isConnectingMode);
  const readOnly          = useBuilderStore((s) => s.readOnly);
  const t = useT();
  const theme = useTheme();
  const rtl = theme.direction === "rtl";
  // The outer edge of the rail: right in LTR, left in RTL.
  const outward = rtl ? "left" : "right";
  const [expanded, setExpanded] = useState(
    () => safeLocalGet(STORAGE_KEY, "false") === "true",
  );
  const [flyout, setFlyout] = useState<{ group: ToolGroupDef; anchor: HTMLElement } | null>(null);

  function toggleExpanded() {
    setExpanded((prev) => {
      const next = !prev;
      safeLocalSet(STORAGE_KEY, String(next));
      return next;
    });
  }


  // Dim all tools when connection mode is on; Joins stays highlighted.
  // F-026-09: the Joins tool is also disabled in a read-only session (it is
  // the only tool that starts a write — other panels stay open for viewing).
  const isToolDisabled = (panel: PanelId) =>
    (isConnectingMode && panel !== "joins") || (readOnly && panel === "joins");
  const visible = (tool: ToolDef) => isToolVisible(tool, access);

  function rowSx(active: boolean, connectActive: boolean, disabled: boolean) {
    return {
      display: "flex",
      alignItems: "center",
      gap: 1,
      px: 0.75,
      borderRadius: 1,
      justifyContent: "flex-start",
      width: "100%",
      minHeight: ROW_HEIGHT,
      color: connectActive ? ui.goldDark : active ? "primary.main" : "text.secondary",
      bgcolor: connectActive ? ui.goldLight : active ? ui.greenBg : "transparent",
      opacity: disabled ? 0.35 : 1,
      border: "1px solid",
      borderColor: connectActive ? "warning.main" : "transparent",
      "&:hover": {
        bgcolor: disabled
          ? "transparent"
          : connectActive
          ? ui.goldLight
          : active
          ? ui.greenBg
          : "action.hover",
      },
      "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: -2 },
      transition: "background-color 150ms, opacity 150ms",
    } as const;
  }

  function rowLabel(label: string, strong: boolean) {
    return (
      <Typography
        variant="caption"
        noWrap
        sx={{
          flexGrow: 1,
          textAlign: "start",
          fontSize: 12,
          letterSpacing: 0,
          fontWeight: strong ? 600 : 400,
          lineHeight: 1.2,
          width: expanded ? "auto" : 0,
          overflow: "hidden",
          textOverflow: "ellipsis",
          opacity: expanded ? 1 : 0,
          transition: "opacity 200ms ease, width 200ms ease",
        }}
      >
        {label}
      </Typography>
    );
  }

  function iconBox(Icon: ToolDef["Icon"]) {
    return (
      <Box sx={{ display: "flex", alignItems: "center", justifyContent: "center", width: 24, flexShrink: 0 }}>
        <Icon sx={{ fontSize: 20 }} />
      </Box>
    );
  }

  function renderTool(tool: ToolDef) {
    const label = t(tool.labelKey);
    const isActive = activePanel === tool.panel;
    const disabled = isToolDisabled(tool.panel);
    const connectActive = isConnectingMode && tool.panel === "joins";
    // A truncated label (long German or French text) keeps its full text in
    // the tooltip; a collapsed rail shows the label only there.
    return (
      <Tooltip key={tool.panel} title={disabled ? "" : label} placement={outward}>
        <ButtonBase
          onClick={() => handleClick(tool.panel)}
          aria-label={label}
          data-testid={`tool-${tool.panel}`}
          disabled={disabled}
          sx={rowSx(isActive, connectActive, disabled)}
        >
          {iconBox(tool.Icon)}
          {rowLabel(label, connectActive || isActive)}
        </ButtonBase>
      </Tooltip>
    );
  }

  function renderGroup(group: ToolGroupDef) {
    const tools = group.tools.filter(visible);
    if (tools.length === 0) return null;
    const label = t(group.labelKey);
    const isActive = tools.some((tl) => tl.panel === activePanel);
    const connectActive = isConnectingMode && tools.some((tl) => tl.panel === "joins");
    const disabled = tools.every((tl) => isToolDisabled(tl.panel));
    const open = flyout?.group.id === group.id;
    const Chevron = rtl ? ChevronLeftIcon : ChevronRightIcon;
    return (
      <Tooltip key={group.id} title={disabled || open ? "" : label} placement={outward}>
        <ButtonBase
          onClick={(e) => setFlyout({ group, anchor: e.currentTarget })}
          aria-label={label}
          aria-haspopup="menu"
          aria-expanded={open ? "true" : "false"}
          aria-controls={open ? `toolbelt-flyout-${group.id}` : undefined}
          data-testid={`tool-group-${group.id}`}
          data-active={isActive ? "true" : "false"}
          data-tools={tools.map((tl) => tl.panel).join(" ")}
          disabled={disabled}
          sx={rowSx(isActive || open, connectActive, disabled)}
        >
          {iconBox(group.Icon)}
          {rowLabel(label, connectActive || isActive)}
          {expanded && <Chevron sx={{ fontSize: 16, flexShrink: 0 }} />}
        </ButtonBase>
      </Tooltip>
    );
  }

  function closeFlyout() {
    setFlyout(null);
  }

  return (
    <Box
      data-testid="toolbelt"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.25,
        p: 0.5,
        pb: 0,
        borderInlineEnd: "1px solid",
        borderColor: "divider",
        bgcolor: "grey.50",
        width: expanded ? EXPANDED_WIDTH : COLLAPSED_WIDTH,
        transition: "width 200ms ease",
        overflow: "hidden",
        flexShrink: 0,
      }}
    >
      <Box
        data-testid="toolbelt-scroll"
        sx={TOOLBELT_SCROLL_SX}
      >
        {RAIL_ENTRIES.map((entry) =>
          entry.kind === "group" ? (
            renderGroup(entry.group)
          ) : entry.kind === "tool" ? (
            visible(entry.tool) && renderTool(entry.tool)
          ) : (
            <Divider key={entry.id} sx={{ my: 0.75, borderColor: palette.slateBorder }} />
          ),
        )}
        <Box sx={{ flexGrow: 1 }} />
        {PINNED_TOOLS.filter(visible).map(renderTool)}
      </Box>
      <Tooltip title={expanded ? t("builder.collapse") : t("builder.expand")} placement={outward}>
        <IconButton
          size="small"
          onClick={toggleExpanded}
          aria-label={expanded ? t("builder.collapse") : t("builder.expand")}
          sx={{ alignSelf: "center", color: "text.secondary", mb: 0.5, flexShrink: 0 }}
        >
          {expanded === !rtl ? <ChevronLeftIcon fontSize="small" /> : <ChevronRightIcon fontSize="small" />}
        </IconButton>
      </Tooltip>
      <Menu
        id={flyout ? `toolbelt-flyout-${flyout.group.id}` : undefined}
        data-testid={flyout ? `toolbelt-flyout-${flyout.group.id}` : undefined}
        anchorEl={flyout?.anchor ?? null}
        open={flyout?.group.tools.some(visible) ?? false}
        onClose={closeFlyout}
        anchorOrigin={{ vertical: "top", horizontal: outward }}
        transformOrigin={{ vertical: "top", horizontal: rtl ? "right" : "left" }}
        slotProps={{
          paper: {
            elevation: 8,
            sx: {
              width: 220,
              mt: -0.75,
              mx: 0.5,
              borderRadius: 2,
              border: 1,
              borderColor: palette.slateBorder,
            },
          },
        }}
        MenuListProps={{
          dense: true,
          "aria-label": flyout ? t(flyout.group.labelKey) : undefined,
          subheader: flyout ? (
            <ListSubheader
              disableSticky
              sx={{
                fontSize: 11,
                fontWeight: 600,
                textTransform: "uppercase",
                lineHeight: "28px",
                color: "text.secondary",
                bgcolor: "transparent",
              }}
            >
              {t(flyout.group.labelKey)}
            </ListSubheader>
          ) : undefined,
        }}
      >
        {flyout?.group.tools.filter(visible).map((tool) => {
          const label = t(tool.labelKey);
          const disabled = isToolDisabled(tool.panel);
          const isActive = activePanel === tool.panel;
          return (
            <MenuItem
              key={tool.panel}
              data-testid={`tool-${tool.panel}`}
              disabled={disabled}
              selected={isActive}
              onClick={() => {
                handleClick(tool.panel);
                closeFlyout();
              }}
              sx={(th) => ({
                minHeight: ROW_HEIGHT,
                color: "text.primary",
                "&:hover, &.Mui-focusVisible": {
                  bgcolor: th.palette.mode === "dark" ? "action.hover" : palette.mint,
                },
              })}
            >
              <ListItemIcon sx={{ minWidth: 30, color: isActive ? "primary.main" : "text.secondary" }}>
                <tool.Icon sx={{ fontSize: 20 }} />
              </ListItemIcon>
              <Tooltip title={label} placement={outward} enterDelay={600}>
                <ListItemText
                  primary={label}
                  primaryTypographyProps={{ noWrap: true, fontSize: 12, fontWeight: isActive ? 600 : 400 }}
                />
              </Tooltip>
            </MenuItem>
          );
        })}
      </Menu>
    </Box>
  );
}
