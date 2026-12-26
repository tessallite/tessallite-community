import { describe, expect, it } from 'vitest';
import type { Measure } from '../types/tessallite';
import { layoutMeasureLibrary } from '../components/ReportBuilder/measureLibraryLayout';

function measure(partial: Partial<Measure> & Pick<Measure, 'id' | 'name'>): Measure {
  return {
    display_name: partial.name,
    default_agg: 'sum',
    measure_type: 'standard',
    ...partial,
  } as Measure;
}

const base = measure({ id: 'base', name: 'base_amount', display_name: 'Base amount' });
const cagr = measure({
  id: 'cagr', name: 'base_amount_cagr', display_name: 'Base amount CAGR',
  variant_of_measure_id: 'base', variant_kind: 'cagr',
});
const ytd = measure({
  id: 'ytd', name: 'base_amount_ytd', display_name: 'Base amount year to date',
  variant_of_measure_id: 'base', variant_kind: 'ytd',
});

describe('layoutMeasureLibrary', () => {
  it('nests variants under the base measure', () => {
    const entries = layoutMeasureLibrary([base, cagr, ytd], [base, cagr, ytd]);
    expect(entries).toHaveLength(1);
    expect(entries[0].measure.id).toBe('base');
    expect(entries[0].variants.map((item) => item.id).sort()).toEqual(['cagr', 'ytd']);
  });

  it('keeps a variant findable when the search does not match the base name', () => {
    const entries = layoutMeasureLibrary([base, cagr, ytd], [cagr]);
    expect(entries).toHaveLength(1);
    expect(entries[0].measure.id).toBe('base');
    expect(entries[0].variants.map((item) => item.id)).toEqual(['cagr']);
  });

  it('shows every variant when the search matches the base', () => {
    const entries = layoutMeasureLibrary([base, cagr, ytd], [base]);
    expect(entries[0].variants.map((item) => item.id).sort()).toEqual(['cagr', 'ytd']);
  });

  it('keeps an allowed variant under its own id when its base is absent from the catalogue', () => {
    const entries = layoutMeasureLibrary([cagr], [cagr]);
    expect(entries).toEqual([{ measure: cagr, variants: [] }]);
    expect(entries[0].measure.id).toBe('cagr');
  });
});
