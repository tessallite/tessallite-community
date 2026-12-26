import { useRef, useEffect, useState } from 'react';
import { Box, Typography, Chip, CircularProgress, Collapse, IconButton } from '@mui/material';
import {
  FilterListOutlined,
  TableRowsOutlined,
  VisibilityOutlined,
  InfoOutlined,
  KeyboardArrowUpOutlined,
} from '@mui/icons-material';
import { tokens } from '../../theme';
import { cardNameSx, cardTagChipSx } from './cardTagChip';
import type { Dimension, WorkingScope, NamedSet, NamedSetPreviewResponse } from '../../types/tessallite';
import { previewNamedSet } from '../../api/modelService';
import { previewErrorMessage, previewWarnings } from './previewMessages';
import { interpolate } from '../../i18n/runtime';
import { strings, templates } from '../../i18n/strings';

interface NamedSetCardProps {
  namedSet: NamedSet;
  dimensions?: Dimension[];
  projectId: string;
  modelId: string;
  personaId?: string;
  scope?: WorkingScope;
  onAddToRows: () => void;
  onAddToColumns: () => void;
  onAddToFilter: () => void;
  onInsertAsFormulas?: (memberCount: number, dimension?: string) => void;
}

function listLabel(type: unknown): string | undefined {
  switch (type) {
    case 'fixedMembers':
    case 'fixed': return strings.namedSetLibrary.fixed;
    case 'topN':
    case 'dynamic_top_n': return strings.namedSetLibrary.dynamic;
    case 'filter':
    case 'filtered': return strings.namedSetLibrary.filtered;
    case 'advanced_mdx': return strings.namedSetLibrary.mdx;
  }
}

function explainDefinition(def: Record<string, unknown> | null): string | null {
  if (!def) return null;
  const type = def.type as string;
  if (type === 'fixedMembers' || type === 'fixed') {
    const members = def.members as unknown[];
    const dim = def.dimension as string;
    return dim ? interpolate(strings.namedSetLibrary.members, { count: members?.length ?? 0, dim }) : null;
  }
  if (type === 'topN' || type === 'dynamic_top_n') {
    if (!def.entity || !def.measure || def.count == null) return null;
    const label = def.direction === 'bottom' ? strings.namedSetLibrary.bottom : strings.namedSetLibrary.top;
    return interpolate(label, { count: String(def.count), entity: String(def.entity), measure: String(def.measure) });
  }
  if (type === 'filter' || type === 'filtered') {
    const conds = def.conditions as unknown[];
    return def.entity ? interpolate(strings.namedSetLibrary.conditions, { entity: String(def.entity), count: conds?.length ?? 0 }) : null;
  }
  return null;
}

export default function NamedSetCard({
  namedSet,
  dimensions = [],
  projectId,
  modelId,
  personaId,
  scope,
  onAddToRows,
  onAddToColumns,
  onAddToFilter,
  onInsertAsFormulas,
}: NamedSetCardProps) {
  const contextKey = JSON.stringify([projectId, modelId, personaId, scope, namedSet.id, namedSet.updated_at]);
  const currentContext = useRef(contextKey);
  const previewRequest = useRef<object | null>(null);
  currentContext.current = contextKey;
  useEffect(() => {
    currentContext.current = contextKey;
    return () => { currentContext.current = ''; previewRequest.current = null; };
  }, [contextKey]);
  useEffect(() => { setChosenDimension(''); setPreview(null); setPreviewOpen(false); setPreviewLoading(false); setPreviewError(null); }, [contextKey]);
  const [chosenDimension, setChosenDimension] = useState('');
  const sql = namedSet.list_type === 'sql_fixed';
  const advanced = namedSet.list_type === 'advanced_mdx';
  const bound = dimensions.find(d => d.id === namedSet.bind_dimension || d.name === namedSet.bind_dimension);
  const dimension = bound?.name || dimensions.find(d => d.name === chosenDimension)?.name;
  const [previewOpen, setPreviewOpen] = useState(false);
  const [preview, setPreview] = useState<NamedSetPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  // Bug-8712: the preview used to swallow every failure and render the generic
  // "No preview data available", which is indistinguishable from a genuinely
  // empty set. The fail-closed 409 and the not-published 404 both need to say
  // what happened and what to do about it.
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [detailsOpen, setDetailsOpen] = useState(false);

  const typeLabel = listLabel(namedSet.list_type) ?? listLabel(namedSet.builder_definition?.type) ?? strings.namedSetLibrary.list;
  const explanation = explainDefinition(namedSet.builder_definition);

  const handlePreviewToggle = async () => {
    if (previewOpen) {
      previewRequest.current = null;
      setPreviewOpen(false);
      setPreviewLoading(false);
      return;
    }
    setPreviewOpen(true);
    if (sql || advanced || !preview || preview.warnings?.length) {
      setPreview(null);
      const request = {};
      previewRequest.current = request;
      const ownsPreview = () => previewRequest.current === request && currentContext.current === contextKey;
      setPreviewLoading(true);
      setPreviewError(null);
      try {
        const result = await previewNamedSet(projectId, modelId, namedSet.id, personaId, scope);
        if (!ownsPreview()) return;
        setPreview(result);
      } catch (e) {
        if (!ownsPreview()) return;
        setPreview(null);
        setPreviewError(previewErrorMessage(e));
      } finally {
        if (ownsPreview()) setPreviewLoading(false);
      }
    }
  };

  const status = namedSet.certification_status === 'certified' ? strings.kpiCard.chipCertified
    : namedSet.certification_status === 'deprecated' ? strings.kpiCard.chipDeprecated
    : namedSet.certification_status;
  const detailRows = [
    namedSet.description && { label: strings.measureCard.detailDescription, value: namedSet.description },
    explanation && { label: strings.measureCard.detailDefinition, value: explanation },
    namedSet.display_folder && { label: strings.measureCard.detailFolder, value: namedSet.display_folder },
    namedSet.certification_status !== 'draft' && { label: strings.kpiCard.detailStatus, value: status },
  ].filter(Boolean) as { label: string; value: string }[];

  return (
    <>
      <Box
        sx={{
          display: 'flex', alignItems: 'center', gap: 0.75,
          pl: '10px', pr: '4px', py: 0, height: 28, minHeight: 28, cursor: 'pointer',
          borderBottom: `1px solid ${tokens.colorBorderLight}`,
          '&:hover': { bgcolor: tokens.colorSubtleFill },
        }}
      >
          <FilterListOutlined sx={{ fontSize: 16, color: tokens.colorTextSecondary, flexShrink: 0 }} />
          <Box sx={{ ...cardNameSx, overflow: 'hidden' }}>
            <Typography
              sx={{
                fontSize: 12, fontWeight: 400,
                color: namedSet.certification_status === 'deprecated' ? tokens.colorTextSecondary : tokens.colorCharcoal,
                textDecoration: namedSet.certification_status === 'deprecated' ? 'line-through' : 'none',
                overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
              }}
            >
              {namedSet.display_name || namedSet.name}
            </Typography>
          </Box>
          <Chip
            label={typeLabel}
            size="small"
            sx={{ ...cardTagChipSx, bgcolor: tokens.colorSubtleFill, color: tokens.colorTextSecondary, fontWeight: 600 }}
          />
          {namedSet.certification_status === 'certified' && (
            <Chip
              label={strings.kpiCard.chipCertified}
              size="small"
              sx={{ ...cardTagChipSx, bgcolor: tokens.colorPrimaryBg, color: tokens.colorPrimary, fontWeight: 600 }}
            />
          )}
          {namedSet.certification_status === 'deprecated' && (
            <Chip
              label={strings.kpiCard.chipDeprecated}
              size="small"
              sx={{ ...cardTagChipSx, bgcolor: tokens.colorGoldBg, color: tokens.colorGoldDark, fontWeight: 600 }}
            />
          )}
          {detailRows.length > 0 && (
            <IconButton
              size="small"
              onClick={(e) => { e.stopPropagation(); setDetailsOpen(v => !v); }}
              title={detailsOpen ? strings.measureCard.hideDetails : strings.measureCard.showDetails}
              aria-label={templates.measureCardDetail.detailsAria(detailsOpen ? strings.measureCard.hideDetails : strings.measureCard.showDetails, namedSet.display_name || namedSet.name)}
              sx={{
                width: 22,
                height: 22,
                color: detailsOpen ? tokens.colorPrimary : tokens.colorTextSecondary,
                '&:hover': { bgcolor: tokens.colorSubtleFill },
              }}
            >
              {detailsOpen ? <KeyboardArrowUpOutlined sx={{ fontSize: 16 }} /> : <InfoOutlined sx={{ fontSize: 15 }} />}
            </IconButton>
          )}
          <Box
            className="ns-actions"
            sx={{ display: 'flex', alignItems: 'center', gap: 0.25, flexShrink: 0 }}
          >
            <IconButton
              onClick={(e) => { e.stopPropagation(); handlePreviewToggle(); }}
              title={strings.fieldCard.previewMembers}
              aria-label={templates.fieldCard.previewMembersAria(namedSet.display_name || namedSet.name)}
              sx={{
                width: 22, height: 22, color: tokens.colorTextSecondary,
                '&:hover': { bgcolor: tokens.colorPrimaryBg, color: tokens.colorPrimary },
              }}
            >
              <VisibilityOutlined sx={{ fontSize: 15 }} />
            </IconButton>
            <IconButton
              onClick={(e) => { e.stopPropagation(); onAddToRows(); }}
              title={strings.fieldCard.addToRows}
              aria-label={templates.hierarchyCard.addToRowsAria(namedSet.display_name || namedSet.name)}
              sx={{
                width: 22, height: 22, color: tokens.colorPrimary,
                '&:hover': { bgcolor: tokens.colorPrimaryBg },
              }}
            >
              <TableRowsOutlined sx={{ fontSize: 15 }} />
            </IconButton>
          </Box>
      </Box>

      <Collapse in={detailsOpen}>
        <Box sx={{ px: 1.25, py: 0.75, bgcolor: tokens.colorSubtleFill, borderBottom: `1px solid ${tokens.colorBorderLight}` }}>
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

      {/* Inline preview panel */}
      {previewOpen && (
        <Box sx={{ px: 1.25, py: 0.75, bgcolor: tokens.colorSubtleFill, borderBottom: `1px solid ${tokens.colorBorderLight}` }}>
          {!previewLoading && !!preview?.warnings?.length && (
            <Box role="status">
              {previewWarnings(preview.warnings).map(warning => (
                <Typography key={warning} sx={{ fontSize: 11, color: tokens.colorGoldDark }}>
                  {warning}
                </Typography>
              ))}
            </Box>
          )}
          {previewLoading ? (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <CircularProgress size={12} />
              <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary }}>{strings.namedSetLibrary.loadingPreview}</Typography>
            </Box>
          ) : preview && preview.items.length > 0 ? (
            <>
              {preview.explanation && !preview.warnings?.length && (
                <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary, mb: 0.5 }}>
                  {preview.explanation}
                </Typography>
              )}
              {preview.items.slice(0, 20).map((item) => (
                <Typography key={item.ordinal} sx={{ fontSize: 11, color: tokens.colorCharcoal, py: 0.125 }}>
                  {item.ordinal}. {item.caption}
                </Typography>
              ))}
              {preview.total_count > 20 && (
                <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary, mt: 0.5 }}>
                  {interpolate(strings.namedSetLibrary.more, { count: preview.total_count - 20 })}
                </Typography>
              )}
              {preview.truncated && (
                <Typography sx={{ fontSize: 10, color: tokens.colorGoldDark, mt: 0.25 }}>
                  {strings.namedSetLibrary.truncated}
                </Typography>
              )}
              <Box sx={{ display: 'flex', gap: 1, mt: 0.75, flexWrap: 'wrap' }}>
                <Box
                  component="button"
                  onClick={onAddToRows}
                  sx={{
                    fontSize: 10, px: 0.75, py: 0.25, borderRadius: 0.5, cursor: 'pointer',
                    border: `1px solid ${tokens.colorPrimary}`, color: tokens.colorPrimary,
                    bgcolor: 'transparent', '&:hover': { bgcolor: tokens.colorPrimaryBg },
                  }}
                >
                  {strings.namedSetLibrary.rows}
                </Box>
                <Box
                  component="button"
                  onClick={onAddToColumns}
                  sx={{
                    fontSize: 10, px: 0.75, py: 0.25, borderRadius: 0.5, cursor: 'pointer',
                    border: `1px solid ${tokens.colorPrimary}`, color: tokens.colorPrimary,
                    bgcolor: 'transparent', '&:hover': { bgcolor: tokens.colorPrimaryBg },
                  }}
                >
                  {strings.namedSetLibrary.columns}
                </Box>
                <Box
                  component="button"
                  onClick={onAddToFilter}
                  sx={{
                    fontSize: 10, px: 0.75, py: 0.25, borderRadius: 0.5, cursor: 'pointer',
                    border: `1px solid ${tokens.colorTextSecondary}`, color: tokens.colorTextSecondary,
                    bgcolor: 'transparent', '&:hover': { bgcolor: tokens.colorSubtleFill },
                  }}
                >
                  {strings.namedSetLibrary.filter}
                </Box>
              </Box>
            </>
          ) : preview?.warnings?.length ? null : (
            <Typography role={previewError ? 'alert' : undefined} sx={{ fontSize: 11, color: tokens.colorTextSecondary }}>
              {previewError ?? strings.namedSetLibrary.previewEmpty}
            </Typography>
          )}
          {sql && !bound && (
            <select aria-label={strings.namedSetLibrary.dimension} value={chosenDimension}
              onChange={event => setChosenDimension(event.target.value)}>
              <option value="">{strings.namedSetLibrary.dimension}</option>
              {dimensions.map(d => <option key={d.id} value={d.name}>{d.display_name || d.name}</option>)}
            </select>
          )}
          {onInsertAsFormulas && ((advanced && !previewError) || (!!preview?.items.length && !preview.warnings?.length)) && (
            <Box component="button" disabled={sql && !dimension}
              onClick={() => onInsertAsFormulas(advanced ? 0 : Math.max(preview!.total_count, preview!.items.length), sql ? dimension : undefined)}
              sx={{ mt: 1, cursor: 'pointer', color: tokens.colorPrimary, bgcolor: 'transparent' }}>
              {strings.namedSetLibrary.cubeSet}
            </Box>
          )}
        </Box>
      )}
    </>
  );
}
