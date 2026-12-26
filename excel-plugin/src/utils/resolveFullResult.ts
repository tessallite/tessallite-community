import { parseVisualArtifact, type TurnResponse, type ResultMeta } from '@tessallite/shared-ui';
import { resultColumnNames, type ArtifactChartMembers } from '@tessallite/shared-ui/utils/artifactValues';
import { tableCellValue } from '@tessallite/shared-ui/utils/spreadsheetLiteral';
import type { ExtractedChartFormats, WorkingScope } from '../types/tessallite';
import { executeQuery } from '../api/queryRouter';
import { worksheetDrillScope, resultDrillColumns, type DrillCoordinates } from './drillMetadata';
import { strings, templates } from '../i18n/strings';
import { buildAnnotationFromCitations, buildChartRowsFromRecords, withAnswerFormats, type ChartAnnotation } from './excelCharts';
import { normalizeAgentSemanticQuery } from './semanticQueryNormalizer';
import { buildExtractionQuery, resultMetaFromExtraction, resultNeedsRefetch } from './resultCompleteness';
import { worksheetColumnType, worksheetColumnTypes, type WorksheetColumnType, type WorksheetValue } from './dataTypes';
import { buildAgentChartPlan, type AgentChartPlan } from './agentChartPlan';

export type ResolvedResult =
  | {
      status: 'ok';
      headers: string[];
      rows: WorksheetValue[][];
      drillCoordinates: DrillCoordinates;
      drillScope: ReturnType<typeof worksheetDrillScope>;
      resultMeta: ResultMeta | null;
      wasRefetched: boolean;
      chartResult?: {
        rows: Record<string, unknown>[];
        members?: ArtifactChartMembers;
        formats?: ExtractedChartFormats;
      };
      columnTypes?: (WorksheetColumnType | undefined)[];
      /**
       * Field metadata for the data being written, from the extraction
       * response or the turn's citations when using the preview.
       */
      annotation: ChartAnnotation | undefined;
    }
  | { status: 'blocked' }
  | { status: 'empty' };

export async function resolveFullResult(
  turn: TurnResponse,
  options: {
    projectId: string | null;
    modelId: string | null;
    activePersonaId: string | null;
    scope?: WorkingScope;
    isCurrent?: () => boolean;
    includeChartMembers?: boolean;
  },
  showToast: (message: string, severity: 'warning') => void,
): Promise<ResolvedResult> {
  const { projectId, modelId, activePersonaId, scope, isCurrent, includeChartMembers } = options;
  const sample = turn.query_result_sample;
  if (!sample || sample.length === 0) return { status: 'empty' };

  const annotation = withAnswerFormats(buildAnnotationFromCitations(turn.citations), turn.result_meta);

  const totalRows = turn.query_result_rows ?? sample.length;
  const isTruncated = resultNeedsRefetch(
    turn.result_meta,
    totalRows,
    sample.length,
  );

  if (isCurrent && !isCurrent()) return { status: 'blocked' };
  // Bug-11139: the caller always passes its working scope (deployed version,
  // principal). Only a chosen fact group or per-model choice means the answer
  // must be extracted again under that choice.
  const scopeChosen = !!scope && (
    !!scope.factGroupId
    || Object.keys(scope.modelFactGroups ?? {}).length > 0
    || Object.keys(scope.modelPersonas ?? {}).length > 0
  );
  if (!isTruncated && !scopeChosen) {
    // The preview is the complete bounded result -- safe to use directly.
    const headers = resultColumnNames(sample[0], turn.result_meta?.result_columns);
    const columns = resultDrillColumns(headers, annotation, turn.result_meta?.column_roles);
    const rows = buildChartRowsFromRecords(headers, sample, annotation, columns, turn.result_meta);
    const columnTypes = headers.map(header =>
      worksheetColumnType(tableCellValue(turn.result_meta?.column_types, header)),
    );
    return {
      status: 'ok', headers, rows, resultMeta: turn.result_meta ?? null, wasRefetched: false,
      drillCoordinates: { columns, rows: sample },
      drillScope: worksheetDrillScope(turn.result_meta?.drill_scope?.model_id === modelId
        ? turn.result_meta.drill_scope : undefined),
      ...(includeChartMembers ? { chartResult: { rows: sample } } : {}),
      ...(columnTypes.some(Boolean) ? { columnTypes } : {}),
      annotation,
    };
  }

  // The preview is incomplete, or a scope is chosen -- request an
  // independently identified extract. A complete preview that cannot be
  // extracted again under the chosen scope is not a truncated one.
  const cannotExtract = (): ResolvedResult => {
    showToast(
      isTruncated
        ? templates.toasts.insertTruncatedWarning(sample.length, totalRows)
        : strings.toasts.insertReplayUnsupported,
      'warning',
    );
    return { status: 'blocked' };
  };
  if (!turn.semantic_query || !projectId || !modelId) {
    // Cannot re-fetch: warn and block rather than silently inserting partial data
    return cannotExtract();
  }

  // R5-07: recipe and compound turns cannot be replayed through the
  // ordinary query endpoint. Block early with a clear message instead
  // of sending a guaranteed-invalid request.
  const rawSQ = turn.semantic_query as Record<string, unknown> | undefined;
  if (rawSQ && (rawSQ.tool === 'run_recipe' || rawSQ.tool === 'compound_query')) {
    return cannotExtract();
  }

  try {
    // Bug-7392: the agent-service stores semantic_query with agent-schema
    // fields (where/having/sort), not the plugin's SemanticQuery shape
    // (filters/order). The unsafe `as SemanticQuery` cast silently dropped
    // filters and ordering, causing re-fetches to insert UNFILTERED numbers.
    const sq = normalizeAgentSemanticQuery(turn.semantic_query);
    // R3-06B: normalizer returns null when predicates are not representable
    if (!sq) {
      showToast(
        strings.toasts.insertReplayUnsupported,
        'warning',
      );
      return { status: 'blocked' };
    }
    // Historical turns may predate the producer's non-replayable marker.
    // A preview column absent from the replay is direct evidence of loss.
    const replayColumns = new Set([...(sq.dimensions ?? []), ...(sq.measures ?? [])]);
    if (Object.keys(sample[0]).some(column => !replayColumns.has(column))) {
      showToast(strings.toasts.insertReplayUnsupported, 'warning');
      return { status: 'blocked' };
    }
    // R3-06C: use the turn's original model, not the pane's current selection
    const turnModelId = sq.modelId || modelId;
    if (scope && turnModelId !== modelId) {
      showToast(strings.toasts.insertReplayUnsupported, 'warning');
      return { status: 'blocked' };
    }
    // Bug-10171: the agent's default presentation cap is not the workbook
    // extraction cap. Omitting it lets /plugin/execute apply its configured
    // extraction maximum and return an explicit complete/has_more contract.
    const extractionQuery = buildExtractionQuery(sq, turn.result_meta);
    const response = await executeQuery(extractionQuery, {
      projectId,
      modelId: turnModelId,
      personaId: activePersonaId || undefined,
      ...scope,
      ...(includeChartMembers ? { includeChartMembers } : {}),
    });
    if (isCurrent && !isCurrent()) return { status: 'blocked' };
    if (response.data && response.data.length > 0) {
      const headers = resultColumnNames(response.data[0], turn.result_meta?.result_columns);
      const originalHeaders = Object.keys(sample[0]);
      if (headers.length !== originalHeaders.length || originalHeaders.some(header => !headers.includes(header))) {
        showToast(strings.toasts.insertReplayUnsupported, 'warning');
        return { status: 'blocked' };
      }
      const extractedAnnotation = withAnswerFormats(response.annotation ?? annotation, turn.result_meta);
      const columns = resultDrillColumns(headers, extractedAnnotation, response.result_meta?.column_roles);
      const rows = buildChartRowsFromRecords(headers, response.data, extractedAnnotation, columns);
      const columnTypes = worksheetColumnTypes(headers, response.annotation);
      return {
        status: 'ok',
        headers,
        rows,
        drillCoordinates: { columns, rows: response.data },
        drillScope: worksheetDrillScope(response.query),
        resultMeta: resultMetaFromExtraction(response, turn.result_meta, extractionQuery),
        wasRefetched: true,
        ...(includeChartMembers ? {
          chartResult: { rows: response.data, members: response.chart_members, formats: response.chart_formats },
        } : {}),
        ...(columnTypes.some(Boolean) ? { columnTypes } : {}),
        annotation: extractedAnnotation,
      };
    }
  } catch {
    // Re-fetch failed (network error, auth expiry, etc.)
    showToast(
      templates.toasts.insertRefetchFailed(sample.length, totalRows),
      'warning',
    );
    return { status: 'blocked' };
  }

  // Bug-6357-B: re-fetch returned empty for a non-empty preview -- block the
  // insert and warn; never silently fall back to the preview rows.
  showToast(
    templates.toasts.insertRefetchEmpty(sample.length, totalRows),
    'warning',
  );
  return { status: 'blocked' };
}

export async function resolveAgentChartPlan(
  turn: TurnResponse,
  resolveResult: (turn: TurnResponse, includeChartMembers: boolean) => Promise<ResolvedResult>,
  showToast: (message: string, severity: 'warning' | 'info') => void,
): Promise<AgentChartPlan | null> {
  if (turn.result_meta?.completeness !== 'complete') {
    showToast(strings.toasts.resultCompletenessRequired, 'warning');
    return null;
  }
  const artifact = parseVisualArtifact(turn.rendered_output, turn.result_meta);
  if (!artifact) return null;
  if (!artifact.chart_type || artifact.chart_type === 'kpi') {
    showToast(
      artifact.chart_type === 'kpi' ? strings.toasts.kpiChartNotSuitable : strings.toasts.noDataToChart,
      'info',
    );
    return null;
  }
  const resolved = await resolveResult(turn, true);
  if (resolved.status !== 'ok' || !resolved.chartResult) return null;
  if (resolved.resultMeta?.completeness !== 'complete') {
    showToast(strings.toasts.resultCompletenessRequired, 'warning');
    return null;
  }
  // The answer's own rows can hold more columns than its chart draws, such as
  // a calculated share. Rows that were read again must match exactly.
  if ((resolved.wasRefetched && artifact.columns.length !== resolved.headers.length)
    || artifact.columns.some(column => !resolved.headers.includes(column))) {
    showToast(strings.toasts.insertReplayUnsupported, 'warning');
    return null;
  }

  const { rows, members, formats } = resolved.chartResult;
  let currentArtifact = artifact;
  if (resolved.wasRefetched) {
    if (formats?.currency_semantics !== 'not_applicable') {
      showToast(strings.toasts.chartFormatsUnavailable, 'warning');
      return null;
    }
    // The extraction sends numeric measures as JSON numbers. A format or a
    // measure role is not evidence that returned text is a number, and the
    // original answer's type metadata does not describe these rows.
    currentArtifact = {
      ...artifact, rows, chart_members: members,
      measure_formats: formats.measure_formats,
      worksheet_formats: formats.worksheet_formats,
      currency_code: undefined,
      column_types: undefined, decimal_columns: undefined,
    };
  } else if (artifact.rows.length !== rows.length || !artifact.chart_members) {
    // The same answer's rows: its own declared types still apply, unwidened.
    currentArtifact = { ...artifact, rows, chart_members: members };
  }
  const columnTypes = resolved.columnTypes;
  const columnTypesByColumn = columnTypes && new Map(resolved.headers.map(
    (header, index) => [header, columnTypes[index]],
  ));
  const plan = buildAgentChartPlan(currentArtifact, columnTypesByColumn);
  if (!plan) showToast(strings.toasts.noDataToChart, 'info');
  return plan;
}
