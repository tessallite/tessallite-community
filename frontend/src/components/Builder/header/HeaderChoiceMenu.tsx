import { useState, type ReactNode } from "react";
import { Alert, IconButton, ListSubheader, Menu, MenuItem, Tooltip, Typography } from "@mui/material";
import { useT } from "../../../i18n";
import { ui } from "../../../theme/tokens";

export interface Choice {
  id: string;
  name: string;
}

interface Props {
  testId: string;
  icon: ReactNode;
  /** Menu heading and the button's name while nothing is chosen. */
  label: string;
  /** Button name while a choice is active; receives the chosen name. */
  activeLabel: (name: string) => string;
  automaticLabel: string;
  choices: Choice[];
  value: string | null;
  onChange: (id: string | null) => void;
  pending: boolean;
  failed: boolean;
  disabled?: boolean;
}

/**
 * One header icon that opens its choices as a menu and closes on a choice.
 * Gold while a choice is active; red outline when the choices failed to load
 * or the stored choice no longer exists (the menu carries the message).
 */
export default function HeaderChoiceMenu({
  testId, icon, label, activeLabel, automaticLabel, choices, value, onChange, pending, failed, disabled = false,
}: Props) {
  const t = useT();
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const missing = !!value && !pending && !failed && !choices.some((c) => c.id === value);
  const active = !!value;
  const unavailable = (id: string) => t("persona.unavailableChoice", { id });
  const currentName = value ? choices.find((c) => c.id === value)?.name ?? unavailable(value) : null;
  const title = currentName ? activeLabel(currentName) : label;

  function choose(id: string | null) {
    onChange(id);
    setAnchor(null);
  }

  return (
    <>
      <Tooltip title={title}>
        <span>
          <IconButton
            data-testid={testId}
            data-active={active ? "true" : "false"}
            aria-label={title}
            aria-haspopup="menu"
            aria-expanded={anchor ? "true" : "false"}
            disabled={disabled}
            onClick={(e) => setAnchor(e.currentTarget)}
            size="small"
            sx={{
              border: 1,
              borderColor: failed || missing ? "error.main" : active ? ui.goldDark : "transparent",
              bgcolor: active ? ui.goldLight : "transparent",
              color: active ? ui.goldDark : "text.secondary",
              "&:hover": { bgcolor: active ? ui.goldLight : "action.hover" },
            }}
          >
            {icon}
          </IconButton>
        </span>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": label, dense: true }}
        slotProps={{ paper: { sx: { minWidth: 220, maxHeight: 420 } } }}
      >
        <ListSubheader>{label}</ListSubheader>
        <MenuItem selected={!value} onClick={() => choose(null)}>
          <em>{automaticLabel}</em>
        </MenuItem>
        {missing && <MenuItem disabled>{unavailable(value!)}</MenuItem>}
        {choices.map((c) => (
          <MenuItem key={c.id} selected={c.id === value} onClick={() => choose(c.id)}>
            {c.name}
          </MenuItem>
        ))}
        {pending && !failed && (
          <Typography role="status" variant="caption" color="text.secondary" sx={{ display: "block", px: 2, py: 0.5 }}>
            {t("persona.choicesLoading")}
          </Typography>
        )}
        {failed && <Alert severity="error" sx={{ mx: 1, my: 0.5 }}>{t("persona.choicesUnavailable")}</Alert>}
        {missing && <Alert severity="warning" sx={{ mx: 1, my: 0.5 }}>{t("persona.invalidChoice")}</Alert>}
      </Menu>
    </>
  );
}
