import { useState, useCallback, useEffect, useRef } from 'react';
import {
  Box, Typography, IconButton, Button, CircularProgress,
  Table, TableHead, TableBody, TableRow, TableCell,
} from '@mui/material';
import { Close, ContentCopy, NavigateNext } from '@mui/icons-material';
import { tokens } from '../../theme';
import { getDrillOptions, drillThrough } from '../../api/queryRouter';
import { drillAccessChanged, drillModelChanged, sameDrillScope, collectDrillRows, DRILL_DEFAULT_SIZE as DRILL_PAGE_SIZE, DRILL_PAGE_LIMIT } from '@tessallite/shared-ui/utils/drillPages';
import { copyTableToClipboard } from '../../utils/popoutExport';
import { tableCellValue } from '@tessallite/shared-ui/utils/spreadsheetLiteral';
import { rowSecurityDeniedAll } from '../../utils/rowSecurity';
import { ApiError, formatApiError } from '../../api/client';
import DrillPathPicker from './DrillPathPicker';
import type { DrillOption, DrillThroughResponse } from '../../types/tessallite';
import { strings, templates } from '../../i18n/strings';
import { classifyDataType, toWorksheetValue, type WorksheetValue } from '../../utils/dataTypes';
import type { InsertMetadata } from '../../hooks/useExcel';
import { tableResultStatus, zoneResultMeta } from '../../utils/reportBuilderActions';
import { excelDateText, excelDateType } from '../../utils/excelDates';
import { excelDecimalNumber, excelNumericDimensionValue } from '../../utils/measureValues';

interface DrillPanelProps {
  open: boolean;
  onClose: () => void;
  measureId: string;
  measureName: string;
  context: Record<string, unknown>;
  workingContextKey?: string;
  projectId?: string;
  modelId?: string;
  onInsertSheet: (headers: string[], rows: WorksheetValue[][], metadata: InsertMetadata) => void;
}

/** The reason a drill request was refused, as the query router stated it. */
function drillErrorMessage(error: unknown): string {
  if (drillAccessChanged(error) && error instanceof ApiError
      && typeof (error.body as { detail?: unknown })?.detail === 'string') return strings.drill.accessChanged;
  if (drillModelChanged(error)) return strings.drill.modelChanged;
  if (!(error instanceof ApiError)) return strings.drill.requestFailed;
  return formatApiError(error);
}

function drillNumericValue(value: unknown, isMeasure: boolean): unknown {
  if (!isMeasure && typeof value === 'number') {
    return excelNumericDimensionValue(value);
  }
  if (typeof value !== 'string') return value;
  return excelDecimalNumber(value, { allowRounding: isMeasure }) ?? value;
}

function worksheetRows(data: DrillThroughResponse, values: DrillThroughResponse['rows']) {
  const numeric = data.columns.map(column => classifyDataType(data.column_types?.[column]) === 'numeric');
  return values.map(row => data.columns.map((column, i) => {
    const value = tableCellValue(row, column);
    return toWorksheetValue(numeric[i] ? drillNumericValue(value, column === data.measure_column) : value);
  }));
}

function freshnessText({ freshness, cache_status }: DrillThroughResponse) {
  const labels = strings.drill;
  const time = (label: string, date?: string | null) => date && label + ' ' + new Date(date).toLocaleString();
  const updates = freshness?.source_invalidations?.length
    ? freshness.source_invalidations.flatMap(update => [
        time(labels.invalidated, update.invalidated_at), time(labels.refreshed, update.last_refreshed_at),
      ])
    : [time(labels.invalidated, freshness?.source_invalidated_at)];
  return [
    cache_status === 'cache_hit' ? labels.cached : freshness?.is_live && !freshness.is_stale
      && !freshness.source_invalidated_at && labels.live,
    freshness?.is_stale && labels.stale,
    freshness?.latest_refresh_failed && labels.refreshFailed,
    time(labels.refreshed, freshness?.last_refreshed_at),
    time(labels.published, freshness?.oldest_working_table_published_at),
    ...updates,
  ].filter(Boolean).join(' · ');
}

interface BreadcrumbSegment {
  label: string;
  onClick?: () => void;
}

/**
 * What the panel asked the query router for: the cell's contributing detail
 * rows, or one hierarchy stepped down a level. Load more replays the same one.
 */
type DrillOperation = { kind: 'detail' } | { kind: 'step'; hierarchyId: string };

function operationRequest(operation: DrillOperation, context: Record<string, unknown>): Record<string, unknown> {
  return operation.kind === 'detail'
    ? { ...context, detail_rows: true }
    : { ...context, hierarchy_id: operation.hierarchyId };
}

export default function DrillPanel({
  open, onClose, measureId, measureName, context, projectId, modelId, onInsertSheet, workingContextKey,
}: DrillPanelProps) {
  const requestKey = JSON.stringify([open, measureId, context, projectId, modelId, workingContextKey]);
  const currentRequest = useRef(requestKey);
  currentRequest.current = requestKey;
  useEffect(() => {
    currentRequest.current = requestKey;
    return () => { currentRequest.current = ''; };
  }, [requestKey]);
  const isCurrent = useCallback(() => currentRequest.current === requestKey, [requestKey]);
  // Advances with every drill request and every reset, so only the latest
  // request may change what the panel shows.
  const generation = useRef(0);
  const [options, setOptions] = useState<DrillOption[]>([]);
  const [operation, setOperation] = useState<DrillOperation | null>(null);
  const [result, setResult] = useState<DrillThroughResponse | null>(null);
  const [loading, setLoading] = useState(false);
  // Bug-8453 / R5 finding F2: row security denied every detail row.
  const [rowSecurityDenied, setRowSecurityDenied] = useState(false);
  const [page, setPage] = useState(0);
  const allRows = result?.rows ?? [];
  const hasMore = !!result && (result.page.has_more || result.complete !== true || !!result.truncated);
  const nextCursor = result?.truncated ? undefined : result?.page.next_cursor;
  const [drillError, setDrillError] = useState<string | null>(null);
  const selectedPath = operation?.kind === 'step' ? operation.hierarchyId : '';

  const clearResult = useCallback(() => {
    setResult(null);
    setRowSecurityDenied(false); setDrillError(null);
  }, []);

  /** Runs one drill request; a cursor continues the operation's loaded rows. */
  const runDrill = useCallback(async (op: DrillOperation, cursor?: string) => {
    const requestGeneration = ++generation.current;
    const live = () => isCurrent() && generation.current === requestGeneration;
    setLoading(true);
    setDrillError(null);
    try {
      const res = await drillThrough(measureId, operationRequest(op, result?.persona_id && !context.persona_id
        ? { ...context, persona_id: result.persona_id } : context), cursor);
      if (!live()) return;
      // Bug-8453 / R5 finding F2: an RLS deny-all returns zero detail rows.
      // An empty drill grid would read as "this cell has no detail", which is
      // a claim about the business rather than about the user's access. On a
      // further page the rows already shown go too, so the notice is the only
      // claim being made.
      if (rowSecurityDeniedAll(res)) {
        clearResult();
        setRowSecurityDenied(true);
        return;
      }
      setRowSecurityDenied(false);
      // A default persona may change between requests. Never combine scopes.
      if (!res.page || !res.model_id?.trim() || (res.persona_id !== null && !res.persona_id?.trim())
          || (cursor && (!result || !sameDrillScope(result, res)))) {
        clearResult();
        setDrillError(strings.errors.stale);
        return;
      }
      if (cursor && result) {
        const rows = [...result.rows, ...res.rows];
        setResult({ ...res, rows, rows_returned: rows.length });
      } else {
        setResult(res);
        setPage(0);
      }
    } catch (e) {
      if (!live()) return;
      // A refused further page keeps the rows already loaded; the notice says
      // why no more came.
      if (!cursor || drillModelChanged(e) || drillAccessChanged(e)) clearResult();
      if (drillModelChanged(e) || (result && drillAccessChanged(e))) {
        setOptions([]);
        setOperation(null);
      }
      setDrillError(result && drillAccessChanged(e) ? strings.drill.accessChanged : drillErrorMessage(e));
    } finally {
      if (live()) setLoading(false);
    }
  }, [measureId, context, isCurrent, result, clearResult]);
  const runDrillRef = useRef(runDrill);
  runDrillRef.current = runDrill;

  useEffect(() => {
    generation.current += 1;
    clearResult();
    setOperation(null); setOptions([]); setPage(0); setLoading(false);
    if (!open || !measureId) return;
    let cancelled = false;
    setLoading(true);

    getDrillOptions(measureId, context)
      .then(opts => {
        if (cancelled || !isCurrent()) return;
        setOptions(opts);
        if (opts.length > 0) {
          setLoading(false);
          return;
        }
        // No hierarchy steps down from this cell: its contributing detail
        // rows are still there to be asked for.
        const detail: DrillOperation = { kind: 'detail' };
        setOperation(detail);
        void runDrillRef.current(detail);
      })
      .catch((e) => {
        if (cancelled || !isCurrent()) return;
        setDrillError(drillErrorMessage(e));
        setOptions([]);
        setLoading(false);
      });
    return () => { cancelled = true; };
  }, [requestKey, isCurrent, clearResult]);

  const startOperation = useCallback((op: DrillOperation) => {
    setOperation(op);
    clearResult();
    void runDrill(op);
  }, [runDrill, clearResult]);
  const handlePathSelect = useCallback(
    (id: string) => startOperation({ kind: 'step', hierarchyId: id }), [startOperation]);
  const handleDetailSelect = useCallback(() => startOperation({ kind: 'detail' }), [startOperation]);

  const loadMore = useCallback(() => {
    if (!nextCursor || !operation) return;
    void runDrill(operation, nextCursor);
  }, [runDrill, operation, nextCursor]);

  const handleCopyTsv = async () => {
    if (!result || !isCurrent()) return;
    const request = generation.current;
    try {
      const dateTypes = result.columns.map(column => excelDateType(result.column_types?.[column]));
      const rows = worksheetRows(result, allRows).map(row =>
        Object.fromEntries(result.columns.map((column, i) => [column, excelDateText(row[i], dateTypes[i]) ?? row[i]])));
      await copyTableToClipboard(result.columns, rows, [], hasMore ? strings.drill.partial : undefined);
    } catch {
      if (isCurrent() && request === generation.current) setDrillError(strings.drill.copyFailed);
    }
  };

  const breadcrumbs: BreadcrumbSegment[] = [
    {
      label: measureName,
      // Back to the path choice; with no hierarchy there is nothing to choose.
      onClick: operation && options.length > 0 ? () => {
        generation.current += 1;
        setOperation(null);
        clearResult();
        setLoading(false);
      } : undefined,
    },
  ];
  if (context.dimension) {
    breadcrumbs.push({ label: String(context.dimension) });
  }
  if (operation?.kind === 'step') {
    const selectedOpt = options.find(o => o.hierarchy_id === operation.hierarchyId);
    if (selectedOpt) {
      breadcrumbs.push({
        label: selectedOpt.current_level_name || selectedOpt.hierarchy_name,
        onClick: () => { void runDrill(operation); },
      });
    }
  } else if (operation?.kind === 'detail') {
    breadcrumbs.push({ label: strings.drill.detailRows });
  }

  const headers = result?.columns ?? [];
  function insertRows(data: DrillThroughResponse, values: DrillThroughResponse['rows'], partial: boolean) {
    if (!isCurrent()) return;
    const columnTypes = data.columns.map(column => data.column_types?.[column]);
    const rows = worksheetRows(data, values);
    onInsertSheet(data.columns, rows, {
      projectId: data.project_id ?? undefined,
      modelId: data.model_id,
      modelLabel: data.model_name?.trim() || data.model_id,
      personaId: data.persona_id ?? undefined,
      personaLabel: data.persona_id ? data.persona_name?.trim() || data.persona_id : strings.persona.default,
      columnTypes: columnTypes.map(excelDateType),
      columnHeaders: data.columns,
      drillUnavailableReason: 'drill_extract',
      ...tableResultStatus(zoneResultMeta({
        data: values, has_more: partial, complete: !partial,
      }), rows.length),
    });
  }

  async function insertAll() {
    if (!result) return;
    const request = ++generation.current;
    const live = () => isCurrent() && generation.current === request;
    setLoading(true);
    setDrillError(null);
    try {
      const data = await collectDrillRows(
        result,
        cursor => drillThrough(measureId, { ...context, persona_id: context.persona_id || result.persona_id || undefined, detail_rows: true, limit: DRILL_PAGE_LIMIT }, cursor),
        live,
      );
      if (!live() || !data) return;
      if (data.status === 'denied') {
        clearResult();
        setRowSecurityDenied(true);
      } else if (data.status === 'incomplete') {
        setDrillError(strings.drill.incomplete);
      } else {
        insertRows(data.first, data.rows, false);
      }
    } catch (error) {
      if (live()) {
        if (drillModelChanged(error) || drillAccessChanged(error)) {
          clearResult();
          setOptions([]);
          setOperation(null);
        }
        setDrillError(drillAccessChanged(error) ? strings.drill.accessChanged : drillErrorMessage(error));
      }
    } finally {
      if (live()) setLoading(false);
    }
  }

  const pagedRows = allRows.slice(page * DRILL_PAGE_SIZE, (page + 1) * DRILL_PAGE_SIZE);
  const totalPages = Math.ceil(allRows.length / DRILL_PAGE_SIZE);

  if (!open) return null;

  return (
    <Box
      sx={{
        position: 'absolute', top: 0, right: 0, width: '100%', height: '100%',
        bgcolor: tokens.colorWhite, zIndex: 100,
        display: 'flex', flexDirection: 'column',
        borderLeft: `1px solid ${tokens.colorBorderLight}`,
      }}
    >
      <Box sx={{ display: 'flex', alignItems: 'center', px: 1.5, py: 0.75, borderBottom: `1px solid ${tokens.colorBorderLight}` }}>
        <Typography sx={{ fontSize: 13, fontWeight: 700, flex: 1 }}>
          {strings.drill.title}
        </Typography>
        <IconButton size="small" aria-label={strings.common.close} onClick={onClose}>
          <Close sx={{ fontSize: 18 }} />
        </IconButton>
      </Box>

      <Box sx={{ px: 1.5, py: 0.5, borderBottom: `1px solid ${tokens.colorBorderLight}`, display: 'flex', alignItems: 'center', gap: 0.25, flexWrap: 'wrap' }}>
        {breadcrumbs.map((seg, i) => (
          <Box key={i} sx={{ display: 'flex', alignItems: 'center', gap: 0.25 }}>
            {i > 0 && <NavigateNext sx={{ fontSize: 14, color: tokens.colorTextSecondary }} />}
            {seg.onClick ? (
              <Typography
                sx={{ fontSize: 11, color: tokens.colorPrimary, cursor: 'pointer', '&:hover': { textDecoration: 'underline' } }}
                onClick={seg.onClick}
              >
                {seg.label}
              </Typography>
            ) : (
              <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary }}>
                {seg.label}
              </Typography>
            )}
          </Box>
        ))}
      </Box>

      {options.length > 0 && (
        <DrillPathPicker
          options={options}
          selectedPath={selectedPath}
          onSelect={handlePathSelect}
          detailSelected={operation?.kind === 'detail'}
          onSelectDetail={handleDetailSelect}
        />
      )}

      {loading && (
        <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
          <CircularProgress size={24} sx={{ color: tokens.colorPrimary }} />
        </Box>
      )}

      {result && !loading && (
        <Box sx={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
          <Box sx={{ px: 1.5, py: 0.5, display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
            <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, flex: 1 }}>
              {operation?.kind === 'step' ? templates.drill.stepRowsLoaded(allRows.length) : templates.drill.detailRowsLoaded(allRows.length)}
              {hasMore ? (nextCursor ? strings.drill.moreAvailable : strings.drill.moreNotLoadable) : ''}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              startIcon={<ContentCopy sx={{ fontSize: 14 }} />}
              onClick={handleCopyTsv}
              sx={{ fontSize: 10, minWidth: 'auto', textTransform: 'none' }}
            >
              {strings.drill.copyTsv}
            </Button>
            <Button
              size="small"
              variant="outlined"
              onClick={() => insertRows(result, allRows, hasMore)}
              sx={{ fontSize: 10, minWidth: 'auto', textTransform: 'none' }}
            >
              {strings.drill.insertSheet}
            </Button>
            <Button size="small" variant="outlined" onClick={insertAll}>
              {strings.drill.insertAll}
            </Button>
          </Box>

          {(result.freshness || result.cache_status) && <Typography variant="caption">{freshnessText(result)}</Typography>}
          {totalPages > 1 && (
            <Box sx={{ px: 1.5, py: 0.25, display: 'flex', alignItems: 'center', gap: 0.5 }}>
              <Button
                size="small"
                variant="text"
                disabled={page === 0}
                onClick={() => setPage(p => p - 1)}
                sx={{ fontSize: 10, minWidth: 'auto', textTransform: 'none' }}
              >
                {strings.drill.prev}
              </Button>
              <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary }}>
                {templates.drill.page(page + 1, totalPages)}
              </Typography>
              <Button
                size="small"
                variant="text"
                disabled={page >= totalPages - 1}
                onClick={() => setPage(p => p + 1)}
                sx={{ fontSize: 10, minWidth: 'auto', textTransform: 'none' }}
              >
                {strings.drill.next}
              </Button>
            </Box>
          )}

          <Box sx={{ flex: 1, overflow: 'auto', px: 0.5 }}>
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  {headers.map((h, i) => (
                    <TableCell key={i} sx={{ fontSize: 10, fontWeight: 600, bgcolor: tokens.colorSubtleFill, py: 0.5 }}>
                      {h}
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {pagedRows.map((row, ri) => (
                  <TableRow key={ri}>
                    {headers.map((header, ci) => (
                      <TableCell key={ci} sx={{ fontSize: 11, py: 0.25 }}>
                        {String(row[header] ?? '')}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Box>

          {hasMore && nextCursor && (
            <Box sx={{ p: 1, display: 'flex', justifyContent: 'center' }}>
              <Button
                size="small"
                variant="text"
                onClick={loadMore}
                disabled={loading}
                sx={{ fontSize: 11, textTransform: 'none', color: tokens.colorPrimary }}
              >
                {strings.drill.loadMore}
              </Button>
            </Box>
          )}
        </Box>
      )}

      {/* Bug-8453 / R5 finding F2: name the permissions restriction rather
          than showing an empty drill grid the user reads as "no detail". */}
      {rowSecurityDenied && !loading && (
        <Box sx={{ flex: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: 3 }}>
          <Typography sx={{ fontSize: 11, color: tokens.colorRed, textAlign: 'center' }}>
            {strings.drill.rowSecurityDenied}
          </Typography>
        </Box>
      )}

      {drillError && !loading && (
        <Box role="alert" sx={{ flex: result ? 'none' : 1, display: 'flex', alignItems: 'center', justifyContent: 'center', p: result ? 1 : 3 }}>
          <Typography sx={{ fontSize: 11, color: tokens.colorRed, textAlign: 'center' }}>
            {drillError}
          </Typography>
        </Box>
      )}
    </Box>
  );
}
