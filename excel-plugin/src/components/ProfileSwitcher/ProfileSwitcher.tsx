import { useState } from 'react';
import {
  IconButton, Menu, MenuItem, ListItemText, Typography, Dialog,
  DialogTitle, DialogContent, DialogActions, Button, Divider, Box,
} from '@mui/material';
import { PersonOutline } from '@mui/icons-material';
import { tokens } from '../../theme';
import type { ConnectionProfile } from '../../utils/storage';
import { strings } from '../../i18n/strings';

function connection(profile: ConnectionProfile) {
  return `${profile.email} / ${profile.tenantId} / ${profile.serverUrl}`;
}

interface ProfileSwitcherProps {
  profiles: ConnectionProfile[];
  activeProfile: ConnectionProfile | null;
  onSwitch: (profileId: string) => void;
  onRemove: (profileId: string) => void;
  onLogout: () => void;
  menuAnchor?: HTMLElement | null;
  onMenuClose?: () => void;
}

export default function ProfileSwitcher({
  profiles,
  activeProfile,
  onSwitch,
  onRemove,
  onLogout,
  menuAnchor,
  onMenuClose,
}: ProfileSwitcherProps) {
  const [anchorEl, setAnchorEl] = useState<HTMLElement | null>(null);
  const [removeTarget, setRemoveTarget] = useState<ConnectionProfile | null>(null);

  const closeMenu = () => { setAnchorEl(null); onMenuClose?.(); };

  return (
    <>
      {menuAnchor === undefined && <IconButton
        size="small"
        title={strings.profileSwitcher.title}
        aria-label={strings.profileSwitcher.switchProfileAria}
        onClick={e => setAnchorEl(e.currentTarget)}
      >
        <PersonOutline sx={{ fontSize: 20, color: tokens.colorTextSecondary }} />
      </IconButton>}

      <Menu
        anchorEl={menuAnchor === undefined ? anchorEl : menuAnchor}
        open={Boolean(menuAnchor === undefined ? anchorEl : menuAnchor)}
        onClose={closeMenu}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
      >
        <Box sx={{ px: 2, py: 0.5 }}>
          <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary, textTransform: 'uppercase' }}>
            {strings.profileSwitcher.title}
          </Typography>
        </Box>

        {profiles.length === 0 && (
          <MenuItem disabled>
            <ListItemText
              primary={strings.profileSwitcher.noSaved}
              primaryTypographyProps={{ fontSize: 12 }}
            />
          </MenuItem>
        )}

        {profiles.map(p => {
          const isActive = activeProfile?.id === p.id;
          return (
            <MenuItem
              key={p.id}
              aria-label={`${p.name} ${connection(p)}`}
              onClick={() => { onSwitch(p.id); closeMenu(); }}
              selected={isActive}
              sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', whiteSpace: 'normal', overflowWrap: 'anywhere' }}
            >
              <ListItemText
                primary={isActive ? `${p.name} \u2713` : p.name}
                secondary={connection(p)}
                primaryTypographyProps={{ fontSize: 13 }}
                secondaryTypographyProps={{ fontSize: 10 }}
              />
              {!isActive && (
                <IconButton
                  aria-label={`${strings.profileSwitcher.remove} ${p.name} ${connection(p)}`}
                  size="small"
                  onClick={e => {
                    e.stopPropagation();
                    setRemoveTarget(p);
                  }}
                  sx={{ ml: 0.5, fontSize: 14, color: tokens.colorTextSecondary }}
                >
                  &times;
                </IconButton>
              )}
            </MenuItem>
          );
        })}

        <Divider />
        <MenuItem
          onClick={() => { closeMenu(); onLogout(); }}
          sx={{ color: tokens.colorRed }}
        >
          <ListItemText
            primary={strings.profileSwitcher.signOut}
            primaryTypographyProps={{ fontSize: 13 }}
          />
        </MenuItem>
      </Menu>

      <Dialog open={Boolean(removeTarget)} onClose={() => setRemoveTarget(null)}>
        <DialogTitle sx={{ fontSize: 14, fontWeight: 700 }}>
          {strings.profileSwitcher.removeTitle}
        </DialogTitle>
        <DialogContent>
          <Typography sx={{ fontSize: 13 }}>
            {strings.profileSwitcher.removeConfirmation}
          </Typography>
          <Typography sx={{ fontSize: 13, overflowWrap: 'anywhere' }}>
            {removeTarget && connection(removeTarget)}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button size="small" onClick={() => setRemoveTarget(null)} sx={{ textTransform: 'none' }}>
            {strings.profileSwitcher.cancel}
          </Button>
          <Button
            size="small"
            variant="contained"
            onClick={() => {
              if (removeTarget) onRemove(removeTarget.id);
              setRemoveTarget(null);
              closeMenu();
            }}
            sx={{ textTransform: 'none' }}
          >
            {strings.profileSwitcher.remove}
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
}
