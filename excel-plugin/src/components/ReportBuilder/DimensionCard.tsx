import { useState } from 'react';
import { Box, Typography, Chip, Collapse, IconButton, Tooltip } from '@mui/material';
import {
  FilterAltOutlined,
  InfoOutlined,
  KeyboardArrowUpOutlined,
  TableRowsOutlined,
  ViewColumnOutlined,
  VisibilityOutlined,
} from '@mui/icons-material';
import { tokens } from '../../theme';
import { cardNameSx, cardTagChipSx } from './cardTagChip';
import { strings, templates } from '../../i18n/strings';
import type { DimensionCompatibilityState } from '../../utils/fieldCompatibility';

interface DimensionCardProps {
  id: string;
  displayName: string;
  description?: string;
  dataType: string;
  sourceType: 'dim' | 'calculated';
  isTimeDimension?: boolean;
  calendarType?: string;
  compatibility?: DimensionCompatibilityState;
  onAssign: (zone: 'rows' | 'columns' | 'filter' | 'slicer') => void;
  onPreviewMembers?: (id: string) => void;
}

export default function DimensionCard({
  id,
  displayName,
  description,
  dataType,
  sourceType,
  isTimeDimension,
  calendarType,
  compatibility,
  onAssign,
  onPreviewMembers,
}: DimensionCardProps) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  const unavailable = Boolean(compatibility?.disabled);
  const unavailableReason = compatibility?.messages[0];
  const tooltip = unavailableReason || (unavailable ? 'Unavailable for the selected measure combination' : undefined);

  const detailRows = [
    description && { label: 'Description', value: description },
    { label: 'Type', value: `${dataType}${sourceType === 'calculated' ? ' - calculated' : ''}` },
    isTimeDimension && calendarType ? { label: 'Calendar', value: calendarType } : null,
  ].filter(Boolean) as { label: string; value: string }[];

  const actions = [
    { zone: 'filter' as const, icon: <FilterAltOutlined sx={{ fontSize: 14 }} />, label: strings.fieldCard.addToFilter, ariaLabel: templates.measureCardDetail.addToFilterAria(displayName) },
    { zone: 'columns' as const, icon: <ViewColumnOutlined sx={{ fontSize: 14 }} />, label: strings.fieldCard.addToColumns, ariaLabel: templates.fieldCard.addToColumnsAria(displayName) },
    { zone: 'rows' as const, icon: <TableRowsOutlined sx={{ fontSize: 14 }} />, label: strings.fieldCard.addToRows, ariaLabel: templates.hierarchyCard.addToRowsAria(displayName) },
  ];

  return (
    <>
      <Box
        sx={{
          display: 'flex',
          alignItems: 'center',
          gap: 0.75,
          pl: '10px',
          pr: '4px',
          py: 0,
          height: 28,
          minHeight: 28,
          borderBottom: `1px solid ${tokens.colorBorderLight}`,
          opacity: unavailable ? 0.62 : 1,
          '&:hover': { bgcolor: tokens.colorSubtleFill },
        }}
      >
        <Typography
          sx={{
            fontSize: 12,
            ...cardNameSx,
            color: tokens.colorCharcoal,
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {displayName}
        </Typography>
        <Chip
          label={dataType}
          size="small"
          sx={{ ...cardTagChipSx, bgcolor: tokens.colorSubtleFill, color: tokens.colorTextSecondary }}
        />
        <IconButton
          size="small"
          onClick={(e) => { e.stopPropagation(); setDetailsOpen(v => !v); }}
          title={detailsOpen ? strings.measureCard.hideDetails : strings.measureCard.showDetails}
          aria-label={templates.measureCardDetail.detailsAria(detailsOpen ? strings.measureCard.hideDetails : strings.measureCard.showDetails, displayName)}
          sx={{
            width: 22,
            height: 22,
            color: detailsOpen ? tokens.colorPrimary : tokens.colorTextSecondary,
            '&:hover': { bgcolor: tokens.colorSubtleFill },
          }}
        >
          {detailsOpen ? <KeyboardArrowUpOutlined sx={{ fontSize: 16 }} /> : <InfoOutlined sx={{ fontSize: 15 }} />}
        </IconButton>
        {onPreviewMembers && (
          <IconButton
            size="small"
            onClick={(e) => { e.stopPropagation(); onPreviewMembers(id); }}
            title={strings.fieldCard.previewMembers}
            aria-label={templates.fieldCard.previewMembersAria(displayName)}
            sx={{ width: 22, height: 22, color: tokens.colorTextSecondary, '&:hover': { bgcolor: tokens.colorSubtleFill } }}
          >
            <VisibilityOutlined sx={{ fontSize: 15 }} />
          </IconButton>
        )}
        <Box sx={{ display: 'flex', gap: 0, flexShrink: 0 }}>
          {actions.map(action => (
            <Tooltip key={action.zone} title={tooltip || action.label}>
              <span>
                <IconButton
                  size="small"
                  onClick={(e) => { e.stopPropagation(); if (!unavailable) onAssign(action.zone); }}
                  disabled={unavailable}
                  title={tooltip || action.label}
                  aria-label={action.ariaLabel}
                  sx={{
                    width: 22,
                    height: 22,
                    color: tokens.colorPrimary,
                    '&:hover': { bgcolor: tokens.colorPrimaryBg },
                  }}
                >
                  {action.icon}
                </IconButton>
              </span>
            </Tooltip>
          ))}
        </Box>
      </Box>
      <Collapse in={detailsOpen}>
        <Box sx={{ px: 1.25, py: 0.75, bgcolor: tokens.colorSubtleFill, borderBottom: `1px solid ${tokens.colorBorderLight}` }}>
          {unavailable && (unavailableReason || compatibility?.compatibleDimensionNames.length) && (
            <Box sx={{ mb: 0.4 }}>
              <Typography sx={{ fontSize: 10, fontWeight: 700, color: tokens.colorTextSecondary, textTransform: 'uppercase', lineHeight: 1.2 }}>
                Compatibility
              </Typography>
              {unavailableReason && (
                <Typography sx={{ fontSize: 11, color: tokens.colorRed, lineHeight: 1.3 }}>
                  {unavailableReason}
                </Typography>
              )}
              {compatibility?.compatibleDimensionNames.length ? (
                <Typography sx={{ fontSize: 11, color: tokens.colorCharcoal, lineHeight: 1.3 }}>
                  Compatible dimensions: {compatibility.compatibleDimensionNames.join(', ')}
                </Typography>
              ) : null}
            </Box>
          )}
          {detailRows.map(row => (
            <Box key={row.label} sx={{ mb: 0.4 }}>
              <Typography sx={{ fontSize: 10, fontWeight: 700, color: tokens.colorTextSecondary, textTransform: 'uppercase', lineHeight: 1.2 }}>
                {row.label}
              </Typography>
              <Typography sx={{ fontSize: 11, color: tokens.colorCharcoal, lineHeight: 1.3 }}>
                {row.value}
              </Typography>
            </Box>
          ))}
        </Box>
      </Collapse>
    </>
  );
}
