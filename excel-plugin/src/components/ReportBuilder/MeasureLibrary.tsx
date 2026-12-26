import { useMemo } from 'react';
import { Box, Typography, Collapse, Skeleton, IconButton } from '@mui/material';
import { ExpandLess, ExpandMore } from '@mui/icons-material';
import { tokens } from '../../theme';
import { strings, templates } from '../../i18n/strings';
import type { Measure, GlossaryEntry } from '../../types/tessallite';
import MeasureCard from './MeasureCard';
import { layoutMeasureLibrary } from './measureLibraryLayout';

interface MeasureLibraryProps {
  measures: Measure[];
  /** Full catalogue, used to nest a search hit under its base measure. */
  catalog?: Measure[];
  searchQuery: string;
  selectedMeasureIds: string[];
  onToggleMeasure: (measureId: string) => void;
  onAddToValues: (measureId: string) => void;
  /** Bug-9747: add a HAVING-style filter on the measure's aggregated value. */
  onAddToFilter?: (measureId: string) => void;
  /** Phase A default: insert as TESSALLITE.VALUE() formula (connectionless). */
  onInsertMeasureAsFunction?: (measureId: string) => void;
  /** Advanced: insert as CUBEVALUE formula (requires workbook connection). */
  onInsertMeasureAsFormula?: (measureId: string) => void;
  expanded: boolean;
  onToggleExpanded: () => void;
  loading?: boolean;
  glossaryEntries?: GlossaryEntry[];
}

export default function MeasureLibrary({
  measures,
  catalog,
  searchQuery,
  selectedMeasureIds,
  onToggleMeasure,
  onAddToValues,
  onAddToFilter,
  onInsertMeasureAsFunction,
  onInsertMeasureAsFormula,
  expanded,
  onToggleExpanded,
  loading,
  glossaryEntries,
}: MeasureLibraryProps) {
  const groupedMeasures = useMemo(() => {
    const source = catalog && catalog.length > 0 ? catalog : measures;
    const entries = layoutMeasureLibrary(source, measures);
    const grouped = new Map<string, typeof entries>();
    const ungrouped: typeof entries = [];
    for (const entry of entries) {
      const folder = entry.measure.display_folder;
      if (folder) {
        const list = grouped.get(folder) ?? [];
        list.push(entry);
        grouped.set(folder, list);
      } else {
        ungrouped.push(entry);
      }
    }
    const result: { folder?: string; entries: typeof entries }[] = [];
    for (const [folder, list] of grouped) result.push({ folder, entries: list });
    if (ungrouped.length > 0) result.push({ entries: ungrouped });
    return result;
  }, [catalog, measures]);

  const visibleCount = groupedMeasures.reduce(
    (count, group) => count + group.entries.reduce(
      (entryCount, entry) => entryCount + 1 + entry.variants.length, 0,
    ),
    0,
  );

  return (
    <>
      <Box
        sx={{
          display: 'flex', alignItems: 'center', px: 1.25, height: 24,
          cursor: measures.length > 0 || loading ? 'pointer' : 'default',
          borderTop: `1px solid ${tokens.colorBorderLight}`,
          borderBottom: `1px solid ${tokens.colorBorderLight}`,
          bgcolor: tokens.colorSubtleFill,
          opacity: measures.length > 0 || loading ? 1 : 0.68,
        }}
        onClick={() => {
          if (measures.length > 0 || loading || searchQuery) onToggleExpanded();
        }}
      >
        <Typography sx={{ fontSize: 10, fontWeight: 700, color: tokens.colorTextSecondary, flex: 1, textTransform: 'uppercase', letterSpacing: '0.03em' }}>
          {strings.library.measuresSection}
        </Typography>
        <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary }}>{visibleCount}</Typography>
        {/* Bug-6710: keyboard path to expand/collapse (header Box is mouse-only). */}
        {(measures.length > 0 || loading || searchQuery) && (
          <IconButton
            size="small"
            onClick={(e) => { e.stopPropagation(); onToggleExpanded(); }}
            aria-expanded={expanded}
            aria-label={templates.library.toggleSectionAria(expanded, strings.library.measuresSection)}
            sx={{ width: 22, height: 22, color: tokens.colorTextSecondary }}
          >
            {expanded ? <ExpandLess sx={{ fontSize: 16 }} /> : <ExpandMore sx={{ fontSize: 16 }} />}
          </IconButton>
        )}
      </Box>
      <Collapse in={expanded}>
        {loading ? (
          <Box sx={{ p: 0.5 }}>
            <Skeleton variant="rectangular" height={28} sx={{ mb: 0.25, borderRadius: 0.5 }} />
            <Skeleton variant="rectangular" height={28} sx={{ mb: 0.25, borderRadius: 0.5 }} />
            <Skeleton variant="rectangular" height={28} sx={{ mb: 0.25, borderRadius: 0.5 }} />
          </Box>
        ) : visibleCount === 0 ? (
          <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, px: 1.5, py: 1 }}>
            {searchQuery ? strings.measureLibrary.noSearchMatch : strings.measureLibrary.noItemsAvailable}
          </Typography>
        ) : (
          groupedMeasures.map((group, gi) => (
            <Box key={gi}>
              {group.folder && (
                <Typography sx={{
                  fontSize: 10, fontWeight: 600, color: tokens.colorTextSecondary,
                  px: 1.25, py: 0.25, minHeight: 20, textTransform: 'uppercase', bgcolor: tokens.colorSubtleFill,
                }}>
                  {group.folder}
                </Typography>
              )}
              {group.entries.map(entry => (
                <Box key={entry.measure.id}>
                  <MeasureCard
                    measure={entry.measure}
                    checked={selectedMeasureIds.includes(entry.measure.id)}
                    onToggle={() => onToggleMeasure(entry.measure.id)}
                    onAddToValues={() => onAddToValues(entry.measure.id)}
                    onAddToFilter={onAddToFilter ? () => onAddToFilter(entry.measure.id) : undefined}
                    onInsertAsFunction={onInsertMeasureAsFunction ? () => onInsertMeasureAsFunction(entry.measure.id) : undefined}
                    onInsertAsFormula={onInsertMeasureAsFormula ? () => onInsertMeasureAsFormula(entry.measure.id) : undefined}
                    glossaryEntries={glossaryEntries}
                  />
                  {entry.variants.map(variant => (
                    <Box key={variant.id} sx={{ pl: 1.5 }}>
                      <MeasureCard
                        measure={variant}
                        checked={selectedMeasureIds.includes(variant.id)}
                        onToggle={() => onToggleMeasure(variant.id)}
                        onAddToValues={() => onAddToValues(variant.id)}
                        onAddToFilter={onAddToFilter ? () => onAddToFilter(variant.id) : undefined}
                        onInsertAsFunction={onInsertMeasureAsFunction ? () => onInsertMeasureAsFunction(variant.id) : undefined}
                        onInsertAsFormula={onInsertMeasureAsFormula ? () => onInsertMeasureAsFormula(variant.id) : undefined}
                        glossaryEntries={glossaryEntries}
                      />
                    </Box>
                  ))}
                </Box>
              ))}
            </Box>
          ))
        )}
      </Collapse>
    </>
  );
}
