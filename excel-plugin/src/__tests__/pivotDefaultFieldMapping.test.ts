/**
 * Insert PivotTable from an agent result failed with "Local PivotTable
 * insertion failed" on every turn (owner report, 2026-09-17).
 *
 * Root cause: the default field mapping used the citation display TITLES
 * ("base amount", "Year (business date ...)") as pivot field names, but the
 * PivotTable hierarchies are named after the data-sheet headers, which are
 * the technical result columns (`base_amount`, `business_date_year`). The
 * exact-match resolution then failed for every zone.
 */
import { describe, expect, it } from 'vitest';

import {
  buildDefaultFieldMapping,
  resolvePivotFieldMapping,
} from '../utils/excelPivotTables';

const ANNOTATION = {
  measures: { base_amount: { title: 'base amount', type: 'measure' } },
  dimensions: {
    business_date_year: { title: 'Year (business date dawte hierarrchy)', type: 'dimension' },
    business_date_month: { title: 'Month (business date dawte hierarrchy)', type: 'dimension' },
    city_name: { title: 'city name', type: 'dimension' },
  },
};

function hierarchies(names: string[]): Map<string, Excel.PivotHierarchy> {
  return new Map(names.map(n => [n, { name: n } as Excel.PivotHierarchy]));
}

describe('buildDefaultFieldMapping for an agent result', () => {
  it('keys the zones by the technical header names, not the display titles', () => {
    const headers = ['city_name', 'base_amount', 'business_date_year', 'business_date_month'];
    const mapping = buildDefaultFieldMapping(headers, ANNOTATION);
    expect(mapping.rowFields).toEqual(['city_name', 'business_date_year', 'business_date_month']);
    expect(mapping.dataFields).toEqual(['base_amount']);
    expect(mapping.columnFields).toEqual([]);
    expect(mapping.filterFields).toEqual([]);
  });

  it('resolves against hierarchies named after the headers (the live failure)', () => {
    const headers = ['base_amount', 'business_date_year', 'business_date_month'];
    const mapping = buildDefaultFieldMapping(headers, ANNOTATION);
    const resolved = resolvePivotFieldMapping(hierarchies(headers), mapping);
    expect(resolved.dataFields.map(h => h.name)).toEqual(['base_amount']);
    expect(resolved.rowFields.map(h => h.name)).toEqual(['business_date_year', 'business_date_month']);
  });

  it('ignores annotated fields that are not in the result', () => {
    const mapping = buildDefaultFieldMapping(['city_name', 'base_amount'], ANNOTATION);
    expect(mapping.rowFields).toEqual(['city_name']);
    expect(mapping.dataFields).toEqual(['base_amount']);
  });

  it('falls back to first-column rows and last-column values without an annotation', () => {
    expect(buildDefaultFieldMapping(['region', 'revenue'])).toEqual({
      rowFields: ['region'],
      columnFields: [],
      dataFields: ['revenue'],
      filterFields: [],
    });
    expect(buildDefaultFieldMapping(['revenue'])).toEqual({
      rowFields: [],
      columnFields: [],
      dataFields: [],
      filterFields: [],
    });
  });

  it('falls back positionally when the annotation matches no header', () => {
    const mapping = buildDefaultFieldMapping(['region', 'revenue'], {
      measures: { other: { title: 'Other', type: 'measure' } },
    });
    expect(mapping.rowFields).toEqual(['region']);
    expect(mapping.dataFields).toEqual(['revenue']);
  });
});
