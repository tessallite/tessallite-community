import { Box, ListItemButton, Typography } from '@mui/material';
import { tokens } from '../../theme';
import type { DrillOption } from '../../types/tessallite';
import { strings } from '../../i18n/strings';

interface DrillPathPickerProps {
  options: DrillOption[];
  selectedPath: string;
  onSelect: (hierarchyId: string) => void;
  /** The cell's contributing detail rows, without stepping a hierarchy down. */
  detailSelected: boolean;
  onSelectDetail: () => void;
}

export default function DrillPathPicker({
  options,
  selectedPath,
  onSelect,
  detailSelected,
  onSelectDetail,
}: DrillPathPickerProps) {
  if (options.length === 0) return null;

  // Each entry is a button: focusable, and Enter or Space runs the same drill
  // request as a click.
  const entrySx = (selected: boolean) => ({
    display: 'block',
    flexGrow: 0,
    p: 0.5,
    px: 1,
    borderRadius: 1,
    fontSize: 11,
    bgcolor: selected ? tokens.colorPrimaryBg : 'transparent',
    border: selected ? `1px solid ${tokens.colorPrimary}` : '1px solid transparent',
    '&:hover': { bgcolor: tokens.colorSubtleFill },
  });

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.25, px: 1.5, py: 0.5 }}>
      <Typography sx={{ fontSize: 11, fontWeight: 600, color: tokens.colorTextSecondary, mb: 0.25 }}>
        {strings.drill.drillPaths}
      </Typography>
      <ListItemButton onClick={onSelectDetail} aria-pressed={detailSelected} sx={entrySx(detailSelected)}>
        <Typography sx={{ fontSize: 11, fontWeight: detailSelected ? 600 : 400 }}>
          {strings.drill.detailRows}
        </Typography>
      </ListItemButton>
      {options.map(o => (
        <ListItemButton
          key={o.hierarchy_id}
          onClick={() => onSelect(o.hierarchy_id)}
          aria-pressed={o.hierarchy_id === selectedPath}
          sx={entrySx(o.hierarchy_id === selectedPath)}
        >
          <Typography sx={{ fontSize: 11, fontWeight: o.hierarchy_id === selectedPath ? 600 : 400 }}>
            {o.hierarchy_name}
          </Typography>
          {o.current_level_name && o.next_level_name && (
            <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary }}>
              {o.current_level_name} {'>'} {o.next_level_name}
            </Typography>
          )}
        </ListItemButton>
      ))}
    </Box>
  );
}
