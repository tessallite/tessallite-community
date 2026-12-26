import { Box, Typography, Select, MenuItem } from '@mui/material';
import { tokens } from '../../theme';
import type { Persona, FactGroup } from '../../types/tessallite';
import { strings } from '../../i18n/strings';

interface PersonaDropdownProps {
  personas: Persona[];
  activePersonaId: string | null;
  onSelect: (persona: Persona | null) => void;
  compact?: boolean;
  factGroups?: FactGroup[];
  activeFactGroupId?: string | null;
  onGroupSelect?: (id: string | null) => void;
  groupsLoading?: boolean;
  groupsError?: boolean;
}

export default function PersonaDropdown({ personas, activePersonaId, onSelect, compact = false,
  factGroups = [], activeFactGroupId, onGroupSelect, groupsLoading, groupsError,
}: PersonaDropdownProps) {
  if (personas.length === 0 && !compact && !onGroupSelect) return null;

  const labelSx = { fontSize: compact ? 10 : 11, fontWeight: compact ? 600 : 400, textTransform: compact ? 'uppercase' : 'none', color: tokens.colorTextSecondary };
  const selectSx = {
    fontSize: compact ? 12 : 11, height: compact ? 26 : 22, borderRadius: '2px',
    '& .MuiSelect-select': { py: 0, pr: 3 },
    ...(!compact && { '& fieldset': { border: 'none' } }),
  };
  const messageSx = { fontSize: 11, color: tokens.colorTextSecondary };
  // One group leaves nothing to choose: the list shows it and is disabled.
  const onlyGroup = factGroups.length === 1 && !activeFactGroupId ? factGroups[0] : null;

  return (
    <Box sx={{ display: 'flex', flexDirection: compact ? 'column' : 'row', alignItems: compact ? 'stretch' : 'center', gap: 0.5 }}>
      <Typography sx={labelSx}>
        {strings.persona.label}
      </Typography>
      <Select
        size="small"
        inputProps={{ 'aria-label': strings.persona.label }}
        value={activePersonaId || ''}
        onChange={e => {
          const pid = e.target.value as string;
          onSelect(pid ? personas.find(p => p.id === pid) || null : null);
        }}
        sx={selectSx}
        displayEmpty
      >
        <MenuItem value="">
          <Typography sx={{ fontSize: 11 }}>{strings.persona.default}</Typography>
        </MenuItem>
        {personas.map(p => (
          <MenuItem key={p.id} value={p.id}>
            <Typography sx={{ fontSize: 11 }}>{p.name}</Typography>
          </MenuItem>
        ))}
        {activePersonaId && !personas.some(p => p.id === activePersonaId) &&
          <MenuItem value={activePersonaId} disabled>{strings.persona.unavailable}</MenuItem>}
      </Select>
      {onGroupSelect && <>
        {groupsLoading ? <Typography role="status" sx={messageSx}>{strings.persona.groupLoading}</Typography>
          : groupsError ? <Typography role="alert" sx={messageSx}>{strings.persona.groupError}</Typography>
          : factGroups.length > 0 || activeFactGroupId ? <>
            <Typography sx={labelSx}>{strings.persona.groupLabel}</Typography>
            <Select size="small" displayEmpty inputProps={{ 'aria-label': strings.persona.groupLabel }} sx={selectSx}
              disabled={Boolean(onlyGroup)}
              value={activeFactGroupId || ''} onChange={e => onGroupSelect(e.target.value || null)}>
              <MenuItem value=""><Typography sx={{ fontSize: 11 }}>{onlyGroup ? onlyGroup.name : strings.persona.automatic}</Typography></MenuItem>
              {!onlyGroup && factGroups.map(group => <MenuItem key={group.id} value={group.id}><Typography sx={{ fontSize: 11 }}>{group.name}</Typography></MenuItem>)}
              {activeFactGroupId && !factGroups.some(group => group.id === activeFactGroupId) &&
                <MenuItem value={activeFactGroupId} disabled>{strings.persona.unavailable}</MenuItem>}
            </Select>
          </> : null}
      </>}
    </Box>
  );
}
