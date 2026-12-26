import type { ResultMeta } from '@tessallite/shared-ui';
import type { DiscoverMembersResponse, ExecuteResponse, SemanticQuery } from '../types/tessallite';

export function incompleteMembers(result: DiscoverMembersResponse): boolean {
  return result.truncated === true || result.complete === false;
}

export function resultNeedsRefetch(
  meta: ResultMeta | null | undefined,
  resultRows: number,
  sampleRows: number,
): boolean {
  return meta?.completeness === 'partial' || resultRows > sampleRows;
}

/** Local PivotTables must be built only from a verified complete population. */
export function canInsertLocalPivot(
  meta: ResultMeta | null | undefined,
): boolean {
  return meta?.completeness === 'complete';
}

export function buildExtractionQuery(
  query: SemanticQuery,
  meta: ResultMeta | null | undefined,
): SemanticQuery {
  // Only known system provenance permits broadening the saved answer.
  // Missing historical metadata is not evidence that its bound was a cap.
  const knownSystemLimit = meta?.limit_source === 'system_default';
  const preserveUserLimit = meta?.limit_source === 'user_requested'
    || (!meta?.limit_source || meta.limit_source === 'unknown') && query.limitIsUserRequested === true;
  return {
    ...query,
    limit: knownSystemLimit ? undefined : query.limit,
    limitIsUserRequested: preserveUserLimit,
  };
}

export function resultMetaFromExtraction(
  response: ExecuteResponse,
  originalMeta?: ResultMeta | null,
  query?: SemanticQuery,
): ResultMeta {
  if (response.result_meta) {
    if (query?.limit !== undefined && query.limitIsUserRequested !== true
      && (!originalMeta || originalMeta.limit_source === 'unknown')) {
      return {
        ...response.result_meta,
        completeness: 'unknown',
        limit_source: 'unknown',
        user_requested_limit: null,
        reasons: [...response.result_meta.reasons, 'historical_limit_provenance_unknown'],
        total_rows: null,
      };
    }
    return response.result_meta;
  }
  return {
    version: 1,
    result_id: null,
    completeness: 'unknown',
    overflow: null,
    reasons: ['missing_extraction_completeness_metadata'],
    rows_returned: response.data.length,
    effective_row_limit: response.row_limit ?? null,
    limit_source: 'unknown',
    user_requested_limit: null,
    total_rows: null,
    total_rows_lower_bound: null,
  };
}
