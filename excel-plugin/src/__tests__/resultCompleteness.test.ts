import { describe, expect, it } from 'vitest';
import type { ResultMeta } from '@tessallite/shared-ui';
import { normalizeAgentSemanticQuery } from '../utils/semanticQueryNormalizer';
import {
  buildExtractionQuery,
  canInsertLocalPivot,
  resultMetaFromExtraction,
  resultNeedsRefetch,
} from '../utils/resultCompleteness';

const completeTopN: ResultMeta = {
  version: 1,
  result_id: 'result-1',
  completeness: 'complete',
  overflow: false,
  reasons: [],
  rows_returned: 100,
  effective_row_limit: 100,
  limit_source: 'user_requested',
  user_requested_limit: 100,
  total_rows: 100,
  total_rows_lower_bound: 100,
};

const queryEcho = {
  measures: ['revenue'], dimensions: [], filters: [], measure_filters: [],
  order_by: [], limit: 50_000, offset: 0, persona_id: null,
};

describe('Excel result completeness contract', () => {
  it('retains an unknown historical top100 bound without labelling it complete', () => {
    const normalized = normalizeAgentSemanticQuery({ measures: ['revenue'], limit: 100 })!;
    const query = buildExtractionQuery(normalized, null);
    expect(query.limit).toBe(100);
    expect(query.limitIsUserRequested).toBe(false);
    const metadata = resultMetaFromExtraction({
      query: queryEcho, data: [{ revenue: 1 }], result_meta: completeTopN,
    }, null, query);
    expect(metadata.completeness).toBe('unknown');
    expect(metadata.limit_source).toBe('unknown');
  });

  it('retains a legacy explicit bound without trusting the historical LLM-present flag', () => {
    const query = normalizeAgentSemanticQuery({ measures: ['revenue'], limit: 100, limit_explicit: true })!;
    expect(buildExtractionQuery(query, null)).toMatchObject({ limit: 100, limitIsUserRequested: false });
  });

  it('blocks calculated output and derived grain before replay can drop them', () => {
    const original = { measures: ['revenue', 'cost'], dimensions: ['country'], limit: 100, replayable: false };
    expect(normalizeAgentSemanticQuery(original)).toBeNull();
    expect(normalizeAgentSemanticQuery({ ...original, replayable: true })).toMatchObject({ measures: ['revenue', 'cost'], dimensions: ['country'] });
    expect(normalizeAgentSemanticQuery({ ...original, replayable: true, projection_refs: [{ alias: 'profit' }] })).toBeNull();
  });

  it('refetches a partial result even when its entire bounded sample is retained', () => {
    expect(resultNeedsRefetch({ ...completeTopN, completeness: 'partial' }, 20, 20)).toBe(true);
  });

  it('preserves the user top-N on extraction replay', () => {
    expect(buildExtractionQuery({ measures: ['revenue'], limit: 100 }, completeTopN)).toMatchObject({
      limit: 100,
      limitIsUserRequested: true,
    });
  });

  it('drops only the Agent default cap so Excel can apply its configured maximum', () => {
    const partialDefault = {
      ...completeTopN,
      completeness: 'partial' as const,
      overflow: true,
      limit_source: 'system_default' as const,
      user_requested_limit: null,
    };
    const query = buildExtractionQuery({ measures: ['revenue'], limit: 1000 }, partialDefault);
    expect(query.limit).toBeUndefined();
    expect(query.limitIsUserRequested).toBe(false);
  });

  it('keeps an Agent-overflow extraction visibly partial when Excel also reaches its maximum', () => {
    const partial = {
      ...completeTopN,
      completeness: 'partial' as const,
      overflow: true,
      limit_source: 'system_default' as const,
      user_requested_limit: null,
      total_rows: null,
      total_rows_lower_bound: 50_001,
    };
    const query = buildExtractionQuery({ measures: ['revenue'], limit: 100 }, partial);
    expect(query.limit).toBeUndefined();
    expect(query.limitIsUserRequested).toBe(false);
    expect(canInsertLocalPivot(partial)).toBe(false);
  });

  it('refuses unknown PivotTable populations but permits verified complete top-N results', () => {
    expect(canInsertLocalPivot({ ...completeTopN, completeness: 'unknown' })).toBe(false);
    expect(canInsertLocalPivot(completeTopN)).toBe(true);
  });

  it('does not infer completeness when an older plugin response lacks metadata', () => {
    const meta = resultMetaFromExtraction({
      query: queryEcho,
      data: [{ revenue: 1 }],
      complete: true,
      has_more: false,
      row_limit: 50_000,
    });
    expect(meta.completeness).toBe('unknown');
    expect(meta.result_id).toBeNull();
  });
});
