/**
 * Shared sizing of a field-list card's name and its small tag chips (data
 * type, Calculated, KPI, Certified, hierarchy type, time unit).
 *
 * Bug-13233 follow-up: the name used `flex: 1` (basis 0), so it only ever got
 * the space left after a fixed-width tag -- a long type such as "character
 * varying" stayed whole while the field name vanished in a narrow pane. The
 * name now starts from its own width, and the tag shrinks far faster, down to
 * a short ellipsized stub, before the name gives way.
 */
export const cardNameSx = {
  flex: '1 1 auto',
  minWidth: 0,
} as const;

export const cardTagChipSx = {
  fontSize: 9,
  height: 14,
  borderRadius: '7px',
  flexShrink: 1000,
  minWidth: 28,
  '& .MuiChip-label': { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
} as const;
