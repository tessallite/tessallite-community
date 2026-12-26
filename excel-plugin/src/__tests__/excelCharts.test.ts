import { describe, it, expect, vi } from 'vitest';
import {
  ChartSeriesLimitError,
  recommendChartType,
  separateColumns,
  buildAnnotationFromCitations,
  buildChartRowsFromRecords,
  createChartOnSheet,
  reportChartAnnotation,
  hasChartColumnRoles,
  prepareChartSource,
  type ChartTypeRecommendation,
} from '../utils/excelCharts';
import * as pivotMembers from '../utils/pivotMembers';
import { pivotZoneResult } from '../utils/zoneQuery';

describe('excelCharts', () => {
  describe('recommendChartType', () => {
    it('returns columnClustered for insufficient data', () => {
      const result = recommendChartType([], []);
      expect(result.chartType).toBe('columnClustered');
      expect(result.confidence).toBe('low');
    });

    it('returns columnClustered for single column', () => {
      const result = recommendChartType(['Name'], [['Alice']]);
      expect(result.chartType).toBe('columnClustered');
      expect(result.confidence).toBe('low');
    });

    it('returns line for time series with annotation', () => {
      const headers = ['Date', 'Revenue'];
      const rows: (string | number)[][] = [
        ['2024-01', 100],
        ['2024-02', 200],
        ['2024-03', 300],
      ];
      const annotation = {
        timeDimensions: { 'Date': { title: 'Date', type: 'time' } },
        measures: { 'Revenue': { title: 'Revenue', type: 'number' } },
      };
      const result = recommendChartType(headers, rows, annotation);
      expect(result.chartType).toBe('line');
      expect(result.confidence).toBe('high');
    });

    it('connects time points only when each category is plotted separately', () => {
      const annotation = {
        dimensions: { channel: { title: 'Channel', type: 'text' } },
        timeDimensions: { quarter: { title: 'Quarter', type: 'number' } },
        measures: { sales: { title: 'Sales', type: 'number' }, margin: { title: 'Margin', type: 'number' } },
      };
      const rows = [[1, 'East', 20, 0.1], [1, 'West', 10, 0.2]];
      const headers = ['quarter', 'channel', 'sales', 'margin'];
      expect(recommendChartType(headers, rows, annotation).chartType).toBe('columnClustered');
      const single = headers.slice(0, 3);
      expect(recommendChartType(single, rows, annotation).chartType).toBe('line');
      expect(prepareChartSource(single, rows, annotation).chartRows).toEqual([['1', 20, 10]]);
    });

    it('returns columnClustered for category + measure with moderate rows', () => {
      const headers = ['Country', 'Revenue', 'Region'];
      const rows: (string | number)[][] = Array.from({ length: 9 }, (_, i) => [`Country${i}`, i * 100, `Region${i % 3}`]);
      const result = recommendChartType(headers, rows);
      expect(['columnClustered', 'barClustered']).toContain(result.chartType);
      expect(result.confidence).toBe('high');
    });

    it('returns barClustered for many categories', () => {
      const headers = ['Country', 'Revenue'];
      const rows: (string | number)[][] = Array.from({ length: 15 }, (_, i) => [`Country${i}`, i * 100]);
      const result = recommendChartType(headers, rows);
      expect(result.chartType).toBe('barClustered');
    });

    it('uses citation annotation to recognize numeric-string measures', () => {
      const headers = ['base_amount', 'account_type'];
      const rows: (string | number)[][] = [
        ['23332917.80', 'CREDIT'],
        ['23055047.22', 'CURRENT'],
      ];
      const annotation = buildAnnotationFromCitations([
        { kind: 'measure', name: 'base_amount', display_name: 'Base amount' },
        { kind: 'dimension', name: 'account_type', display_name: 'Account type' },
      ]);
      const result = recommendChartType(headers, rows, annotation);
      expect(result.chartType).toBe('columnClustered');
      expect(result.reason).toContain('categories');
    });

    it('treats an uncited column in a partial annotation as a category', () => {
      const headers = ['fiscal_period', 'revenue'];
      const rows: (string | number)[][] = [
        ['FY2024', 100],
        ['FY2025', 200],
      ];
      const annotation = {
        measures: { revenue: { title: 'Revenue', type: 'sum' } },
      };
      const result = recommendChartType(headers, rows, annotation);
      expect(result.chartType).toBe('columnClustered');
      expect(result.confidence).toBe('high');
    });

    it.each([
      { value: 30, chartType: 'columnClustered' },
      { value: -30, chartType: 'columnClustered' },
    ])('recommends $chartType for a small single series containing $value', ({ value, chartType }) => {
      const headers = ['Category', 'Value'];
      const rows: (string | number)[][] = [
        ['A', 30],
        ['B', 40],
        ['C', value],
      ];
      const result = recommendChartType(headers, rows);
      expect(result.chartType).toBe(chartType);
    });

    it.each([
      { annotated: true, amount: -120 },
      { annotated: false, amount: 120 },
    ])('plots every cross-tab member on a value axis (annotated: $annotated, amount: $amount)', ({ annotated, amount }) => {
      const { headers, rows, columns } = pivotZoneResult([
        { region: 'North', year: 2025, revenue: 100 }, { region: 'North', year: 2026, revenue: amount },
        { region: 'South', year: 2025, revenue: null }, { region: 'South', year: 2026, revenue: 90 },
        { region: '2024', year: 2026, revenue: 0 },
      ], ['region'], ['year'], ['revenue'], annotated ? { region: 'Region', year: 'Year', revenue: 'Revenue' } : {});
      const annotation = reportChartAnnotation(annotated ? {
        measures: { revenue: { title: 'Revenue', type: 'sum' } },
        dimensions: { region: { title: 'Region', type: 'text' }, year: { title: 'Year', type: 'integer' } },
      } : undefined, headers, columns);
      expect(prepareChartSource(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', '2025', '2026'],
        chartRows: [['North', 100, amount], ['South', '', 90], ['2024', '', 0]],
      });
      expect(recommendChartType(headers, rows, annotation).chartType).toBe('columnClustered');
    });

    it.each([false, true])('keeps a single Columns series across two Rows dimensions (time axis: %s)', timeAxis => {
      const first = timeAxis ? '2025-01-01' : 'North';
      const second = timeAxis ? '2025-02-01' : 'South';
      const { headers, rows, columns } = pivotZoneResult([
        { period: first, product: 'A', year: 2025, revenue: 100 },
        { period: first, product: 'B', year: 2025, revenue: 120 },
        { period: second, product: 'A', year: 2025, revenue: 90 },
      ], ['period', 'product'], ['year'], ['revenue'], { period: 'Period', product: 'Product' });
      const annotation = reportChartAnnotation(
        timeAxis ? { timeDimensions: { period: { title: 'Period', type: 'date' } } } : undefined, headers, columns,
      );
      expect(separateColumns(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', '2025'],
        chartRows: [[`${first} / A`, 100], [`${first} / B`, 120], [`${second} / A`, 90]],
      });
    });

    it('uses the allocated roles when a series caption matches a time dimension key', () => {
      const { headers, rows, columns } = pivotZoneResult([
        { order_date: '2025-01-01', channel: 'order_date', revenue: 100 },
        { order_date: '2025-02-01', channel: 'order_date', revenue: 120 },
      ], ['order_date'], ['channel'], ['revenue'], { order_date: 'Order date' });
      const timeField = { order_date: { title: 'Order date', type: 'date' } };
      const annotation = reportChartAnnotation({ timeDimensions: timeField }, headers, columns);
      expect(hasChartColumnRoles(headers, annotation)).toBe(true);
      expect(recommendChartType(headers, rows, annotation).chartType).toBe('line');
      expect(separateColumns(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', 'order_date'],
        chartRows: [['2025-01-01', 100], ['2025-02-01', 120]],
      });
    });

    it('keeps the time role on the allocated header when Rows titles coincide', () => {
      const { headers, rows, columns } = pivotZoneResult([
        { period: 'A', order_date: '2025-01-01', channel: 'Online', revenue: 100 },
        { period: 'B', order_date: '2025-02-01', channel: 'Online', revenue: 120 },
      ], ['period', 'order_date'], ['channel'], ['revenue'], { period: 'Period', order_date: 'Period' });
      const annotation = reportChartAnnotation({
        dimensions: {
          period: { title: 'Period', type: 'text' },
        },
        timeDimensions: {
          order_date: { title: 'Period', type: 'date', id: 'order-date-id' },
        },
      }, headers, columns);
      expect(headers).toEqual(['Period', 'Period (2)', 'Online']);
      expect(annotation?.dimensions?.period?.headers).toEqual(['Period']);
      expect(annotation?.timeDimensions?.order_date).toEqual({
        title: 'Period', type: 'date', id: 'order-date-id', headers: ['Period (2)'],
      });
      expect(hasChartColumnRoles(headers, annotation)).toBe(true);
      expect(recommendChartType(headers, rows, annotation).chartType).toBe('columnClustered');
      expect(separateColumns(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', 'Online'],
        chartRows: [['A / 2025-01-01', 100], ['B / 2025-02-01', 120]],
      });
    });

    it('provides a reason for every recommendation', () => {
      const headers = ['X', 'Y'];
      const rows: (string | number)[][] = [['a', 1], ['b', 2]];
      const result = recommendChartType(headers, rows);
      expect(result.reason).toBeTruthy();
    });
  });

  describe('separateColumns', () => {
    it.each([
      { cost: 900, chartType: 'columnClustered' },
      { cost: -900, chartType: 'columnClustered' },
    ])('puts dimensions first and recommends $chartType with a second series containing $cost', ({ cost, chartType }) => {
      const headers = ['region', 'revenue', 'cost'];
      const rows: (string | number)[][] = [
        ['North', 1000, 500],
        ['South', 2000, cost],
      ];
      const annotation = {
        dimensions: { region: { title: 'region', type: 'string' } },
        measures: { revenue: { title: 'revenue', type: 'number' }, cost: { title: 'cost', type: 'number' } },
      };
      const { chartHeaders, chartRows } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['Category', 'revenue', 'cost']);
      expect(chartRows[0]).toEqual(['North', 1000, 500]);
      expect(chartRows[1]).toEqual(['South', 2000, cost]);
      expect(recommendChartType(headers, rows, annotation).chartType).toBe(chartType);
    });

    it('refuses a sparse two-dimension chart with the full series count before expanding it', () => {
      const memberCount = 25_000;
      const rows = Array.from({ length: memberCount }, (_, i) => [`Region ${i}`, `Product ${i}`, 1]);
      rows.push(['Region 1', 'Product 0', 2]);
      const headers = ['region', 'product', 'revenue'];
      const annotation = {
        dimensions: { region: { title: 'Region', type: 'text' }, product: { title: 'Product', type: 'text' } },
        measures: { revenue: { title: 'Revenue', type: 'sum' } },
      };
      // Stop a regression at the start of expansion, before it allocates 625 million cells.
      const captions = vi.spyOn(pivotMembers, 'distinctPivotMemberCaptions').mockImplementation(() => {
        throw new Error('Chart expansion exceeded the test budget');
      });
      try {
        expect(() => prepareChartSource(headers, rows, annotation)).toThrow(expect.objectContaining({
          constructor: ChartSeriesLimitError,
          seriesCount: memberCount,
          maxSeries: 255,
        }));
      } finally {
        captions.mockRestore();
      }
    });

    it('pivots two dimensions with one measure (first dimension on X when cardinalities tie)', () => {
      // Bug-10062 / product rule 2026-09-16: previously concatenated into
      // "North / Widget"; a two-dimension breakdown is a 2-D chart.
      const headers = ['region', 'product', 'revenue'];
      const rows: (string | number)[][] = [
        ['North', 'Widget', 1000],
      ];
      const annotation = {
        dimensions: { region: { title: 'region', type: 'string' }, product: { title: 'product', type: 'string' } },
        measures: { revenue: { title: 'revenue', type: 'number' } },
      };
      const { chartHeaders, chartRows } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['region', 'Widget']);
      expect(chartRows[0]).toEqual(['North', 1000]);
    });

    it('Bug-10062: pivots a time dimension + one category dimension + one measure into wide form instead of flattening both into one label', () => {
      // Reproduces "trend of X in the last N months broken by city" -- the
      // agent-service's own multi_line shape (date_dims==1, cat_dims==1,
      // measures==1). Before the fix, dimIndices combined city+month into a
      // single joined "Berlin / 2025 / 9" category label and the chart lost
      // the per-city breakdown entirely.
      const headers = ['city', 'month', 'base_amount'];
      const rows: (string | number)[][] = [
        ['Berlin', '2025-09', 1823205.5],
        ['Paris', '2025-09', 1914342.7],
        ['Berlin', '2025-10', 1892581.86],
        ['Paris', '2025-10', 1915819.45],
      ];
      const annotation = {
        dimensions: { city: { title: 'City', type: 'string' } },
        timeDimensions: { month: { title: 'Month', type: 'time' } },
        measures: { base_amount: { title: 'base_amount', type: 'number' } },
      };
      const { chartHeaders, chartRows, categoryAxisTitle } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['Month', 'Berlin', 'Paris']);
      expect(chartRows).toEqual([
        ['2025-09', 1823205.5, 1914342.7],
        ['2025-10', 1892581.86, 1915819.45],
      ]);
      expect(categoryAxisTitle).toBe('Month');
    });

    it.each([false, true])('keeps returned calendar parts without inferring grain from the header when backing captions are supplied: %s', ranked => {
      // Reproduces a real Ask-Tessallite result: the agent-service returns the
      // date as two separate part columns instead of one combined date column.
      // Both columns are still `timeDimensions` in the annotation, so the fix
      // must accept ANY number of time columns, not just exactly one.
      const headers = ['base_amount', 'account_type', 'business_date_calendar_year', 'business_date_calendar_month'];
      const rows: (string | number)[][] = [
        [737167.8, 'CREDIT', 2025, 8],
        [687421.96, 'CURRENT', 2025, 8],
        [2985552.95, 'CREDIT', 2025, 9],
        [2981824.06, 'CURRENT', 2025, 9],
      ];
      const annotation = {
        measures: { base_amount: { title: 'base_amount', type: 'number' } },
        dimensions: { account_type: { title: 'account_type', type: 'string' } },
        timeDimensions: {
          business_date_calendar_year: { title: 'Year', type: 'integer' },
          business_date_calendar_month: { title: 'Month', type: 'integer' },
        },
      };
      const { chartHeaders, chartRows, categoryAxisTitle } = separateColumns(
        headers, rows, annotation, ranked ? rows : undefined,
      );
      expect(chartHeaders).toEqual(['Year / Month', 'CREDIT', 'CURRENT']);
      expect(chartRows).toEqual([
        ['2025-8', 737167.8, 687421.96],
        ['2025-9', 2985552.95, 2981824.06],
      ]);
      expect(categoryAxisTitle).toBe('Year / Month');
    });

    it('Bug-10062: two category dimensions and one measure pivot too -- the higher-cardinality dimension takes the X axis', () => {
      // Product rule 2026-09-16: a 2-D breakdown is a pivot whether or not a
      // date is involved. Three cities x two segments: cities on X, segments
      // as series (shorter legend).
      const headers = ['segment', 'city', 'base_amount'];
      const rows: (string | number)[][] = [
        ['Retail', 'Berlin', 1], ['Retail', 'Paris', 2], ['Retail', 'Rome', 3],
        ['Corporate', 'Berlin', 4], ['Corporate', 'Paris', 5], ['Corporate', 'Rome', 6],
      ];
      const annotation = {
        dimensions: {
          segment: { title: 'Segment', type: 'string' },
          city: { title: 'City', type: 'string' },
        },
        measures: { base_amount: { title: 'base_amount', type: 'number' } },
      };
      const { chartHeaders, chartRows, categoryAxisTitle } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['City', 'Retail', 'Corporate']);
      expect(chartRows).toEqual([
        ['Berlin', 1, 4],
        ['Paris', 2, 5],
        ['Rome', 3, 6],
      ]);
      expect(categoryAxisTitle).toBe('City');
    });

    it('Bug-10062: two dimensions pivot without any annotation (unrecognised time strings, no citations)', () => {
      // The live failure: "2025-09-01T00:00:00Z" was not recognised as a date
      // and there were no citations. It must still pivot as a plain 2-D chart.
      const headers = ['city_name', 'business_date_month', 'base_amount'];
      const rows: (string | number)[][] = [
        ['Birmingham', 'P1', 999820.64], ['London', 'P1', 918497.85],
        ['Birmingham', 'P2', 1871331.56], ['London', 'P2', 1946224.31],
        ['Birmingham', 'P3', 1], ['London', 'P3', 2],
      ];
      const { chartHeaders, chartRows } = separateColumns(headers, rows, undefined);
      expect(chartHeaders).toEqual(['business_date_month', 'Birmingham', 'London']);
      expect(chartRows).toEqual([
        ['P1', 999820.64, 918497.85],
        ['P2', 1871331.56, 1946224.31],
        ['P3', 1, 2],
      ]);
    });

    it.each([false, true])('keys categorical axis members by typed value, not by a time-formatted caption (reverse: %s)', reverse => {
      const annotation = {
        dimensions: { product: { title: 'Product', type: 'text' }, region: { title: 'Region', type: 'text' } },
        measures: { revenue: { title: 'Revenue', type: 'number' } },
      };
      const rows: (string | number)[][] = [
        ['A', 'Retail', 10], [' A', 'Retail', 20],
        ['2024-01-01', 'Retail', 30], ['2024-01-01T00:00:00Z', 'Retail', 40],
      ];
      if (reverse) rows.reverse();
      const { chartHeaders, chartRows } = separateColumns(['product', 'region', 'revenue'], rows, annotation);
      expect(chartHeaders).toEqual(['Product', 'Retail']);
      expect(chartRows).toEqual(rows.map(([product, , revenue]) => [product, revenue]));
    });

    it('refuses a repeated typed chart coordinate instead of overwriting its value', () => {
      const annotation = {
        dimensions: { product: { title: 'Product', type: 'text' }, region: { title: 'Region', type: 'text' } },
        measures: { revenue: { title: 'Revenue', type: 'number' } },
      };
      expect(() => separateColumns(['product', 'region', 'revenue'], [
        ['A', 'Retail', 10], ['B', 'Retail', 5], ['A', 'Retail', 20],
      ], annotation)).toThrow('Duplicate chart coordinate');
    });

    it('gives flattened tuples that join to the same caption distinct category labels', () => {
      const annotation = {
        dimensions: {
          a: { title: 'A', type: 'text' }, b: { title: 'B', type: 'text' }, c: { title: 'C', type: 'text' },
        },
        measures: { revenue: { title: 'Revenue', type: 'number' } },
      };
      const { chartRows } = separateColumns(['a', 'b', 'c', 'revenue'], [
        ['A / B', 'C', 'D', 1],
        ['A', 'B / C', 'D', 2],
      ], annotation);
      expect(chartRows).toEqual([['A / B / C / D', 1], ['A / B / C / D (2)', 2]]);
    });

    it('Bug-10062: three dimensions with no time axis still flatten (no 2-D pivot is defined)', () => {
      const headers = ['city', 'segment', 'channel', 'base_amount'];
      const rows: (string | number)[][] = [['Berlin', 'Retail', 'Web', 1000]];
      const annotation = {
        dimensions: {
          city: { title: 'City', type: 'string' },
          segment: { title: 'Segment', type: 'string' },
          channel: { title: 'Channel', type: 'string' },
        },
        measures: { base_amount: { title: 'base_amount', type: 'number' } },
      };
      const { chartHeaders, chartRows, categoryAxisTitle } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['Category', 'base_amount']);
      expect(chartRows[0]).toEqual(['Berlin / Retail / Web', 1000]);
      expect(categoryAxisTitle).toBeUndefined();
    });

    it('uses heuristics without annotation', () => {
      const headers = ['name', 'value'];
      const rows: (string | number)[][] = [['A', 10], ['B', 20]];
      const { chartHeaders, chartRows } = separateColumns(headers, rows);
      expect(chartHeaders[0]).toBe('Category');
      expect(chartRows[0][0]).toBe('A');
      expect(chartRows[0][1]).toBe(10);
    });

    it('keeps canonical integer identifiers as categories without annotation', () => {
      const headers = ['year', 'postal_code', 'amount'];
      const rows: (string | number)[][] = [
        ['2024', '90210', 23332917.8],
        ['2025', '10001', 23055047.22],
      ];
      const { chartHeaders, chartRows } = separateColumns(headers, rows);
      // Both identifier-shaped columns stay categories; with two categories
      // and one measure the result pivots (Bug-10062): year on X (tie ->
      // first column), postal codes as series, blanks where a combination
      // has no row.
      expect(chartHeaders).toEqual(['year', '90210', '10001']);
      expect(chartRows).toEqual([
        ['2024', 23332917.8, ''],
        ['2025', '', 23055047.22],
      ]);
      const result = recommendChartType(headers, rows);
      expect(result.chartType).toBe('columnClustered');
      expect(result.confidence).toBe('high');
    });

    it('does not reuse the first all-numeric column as a measure', () => {
      const headers = ['left_value', 'right_value'];
      const rows: (string | number)[][] = [[1, 2], [3, 4]];
      const { chartHeaders, chartRows } = separateColumns(headers, rows);
      expect(chartHeaders).toEqual(['Category', 'right_value']);
      expect(chartRows).toEqual([
        ['1', 2],
        ['3', 4],
      ]);
      const result = recommendChartType(headers, rows);
      expect(result.chartType).toBe('columnClustered');
      expect(result.confidence).toBe('high');
    });

    it('keeps returned measure text as text in flat and pivoted chart ranges', () => {
      const annotation = buildAnnotationFromCitations([
        { kind: 'dimension', name: 'account_type', display_name: 'account type' },
        { kind: 'dimension', name: 'channel', display_name: 'channel' },
        { kind: 'measure', name: 'grade', display_name: 'grade' },
      ]);
      const flat = separateColumns(['grade', 'account_type'], [
        ['0042', 'CREDIT'],
        ['2.50', 'CURRENT'],
      ], annotation);
      expect(flat.chartRows).toEqual([['CREDIT', '0042'], ['CURRENT', '2.50']]);
      const pivoted = separateColumns(['account_type', 'channel', 'grade'], [
        ['CREDIT', 'Web', '0042'],
        ['CURRENT', 'Web', 7],
      ], annotation);
      expect(pivoted.chartRows).toEqual([['CREDIT', '0042'], ['CURRENT', 7]]);
    });

    it('treats an uncited text-year column as a category in an annotated answer', () => {
      const headers = ['fiscal_year', 'revenue'];
      const rows: (string | number)[][] = [
        ['FY2024', 100],
        ['FY2025', 200],
      ];
      const annotation = {
        measures: { revenue: { title: 'revenue', type: 'number' } },
      };
      const { chartHeaders, chartRows } = separateColumns(headers, rows, annotation);
      expect(chartHeaders).toEqual(['Category', 'revenue']);
      expect(chartRows).toEqual([
        ['FY2024', 100],
        ['FY2025', 200],
      ]);
    });

    it('retains one annotated scalar measure with a synthetic category', () => {
      const headers = ['Revenue'];
      const rows: (string | number)[][] = [[1000]];
      const annotation = {
        measures: { Revenue: { title: 'Revenue', type: 'number' } },
      };

      expect(separateColumns(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', 'Revenue'],
        chartRows: [['Result', 1000]],
      });
    });

    it('retains every annotated measure-only series', () => {
      const headers = ['Revenue', 'Cost'];
      const rows: (string | number)[][] = [[1000, 800]];
      const annotation = {
        measures: {
          Revenue: { title: 'Revenue', type: 'number' },
          Cost: { title: 'Cost', type: 'number' },
        },
      };

      expect(separateColumns(headers, rows, annotation)).toEqual({
        chartHeaders: ['Category', 'Revenue', 'Cost'],
        chartRows: [['Result', 1000, 800]],
      });
      const recommendation = recommendChartType(headers, rows, annotation);
      expect(recommendation.chartType).toBe('columnClustered');
      expect(recommendation.confidence).toBe('low');
    });

    it('never classifies numeric-looking text as an unannotated measure', () => {
      const headers = ['reference', 'amount'];
      const rows: (string | number)[][] = [
        ['00123', 10],
        ['23332917.80', 20],
      ];
      const { chartHeaders, chartRows } = separateColumns(headers, rows);
      expect(chartHeaders).toEqual(['Category', 'amount']);
      expect(chartRows).toEqual([
        ['00123', 10],
        ['23332917.80', 20],
      ]);
      const result = recommendChartType(headers, rows);
      expect(result.chartType).toBe('columnClustered');
    });
  });

  describe('buildChartRowsFromRecords (Bug-9737)', () => {
    it('converts only declared decimal measure strings and keeps other returned text', () => {
      const annotation = buildAnnotationFromCitations([
        { kind: 'measure', name: 'transaction_count', display_name: 'Transaction count' },
        { kind: 'measure', name: 'grade', display_name: 'Grade' },
        { kind: 'dimension', name: 'account_code', display_name: 'Account code' },
      ]);
      const headers = ['transaction_count', 'grade', 'account_code', 'active'];
      const records = [
        { transaction_count: '1.0E+5', grade: '0042', account_code: '0042', active: false },
        { transaction_count: '12.50', grade: '2.50', account_code: '7', active: true },
      ];
      expect(buildChartRowsFromRecords(headers, records, annotation, undefined, {
        decimal_columns: ['transaction_count'],
      })).toEqual([[100000, '0042', '0042', false], [12.5, '2.50', '7', true]]);
      expect(buildChartRowsFromRecords(headers, records, annotation)).toEqual([
        ['1.0E+5', '0042', '0042', false], ['12.50', '2.50', '7', true],
      ]);
    });

    it('writes a chart range with text categories and numeric measures', async () => {
      const annotation = buildAnnotationFromCitations([
        { kind: 'measure', name: 'base_amount', display_name: 'Base amount' },
        { kind: 'dimension', name: 'account_type', display_name: 'Account type' },
      ]);
      const headers = ['base_amount', 'account_type'];
      const rows = buildChartRowsFromRecords(headers, [
        { base_amount: '23332917.80', account_type: '0042' },
        { base_amount: '23055047.22', account_type: '2024-01-15' },
      ], annotation, undefined, { decimal_columns: ['base_amount'] });
      const setFormat = vi.fn();
      const setValues = vi.fn();
      const range = {
        set values(values: (string | number)[][]) { setValues(values); },
        set numberFormat(format: (string | null)[][]) { setFormat(format); },
      };
      const chart = { setPosition: vi.fn(), title: { text: '' } };
      const sheet = {
        getRangeByIndexes: vi.fn(() => range),
        charts: { add: vi.fn(() => chart) },
      };
      vi.stubGlobal('Excel', { ChartSeriesBy: { columns: 'Columns' } });
      try {
        await createChartOnSheet(
          { sync: vi.fn() } as unknown as Excel.RequestContext,
          'Pie' as Excel.ChartType, sheet as unknown as Excel.Worksheet,
          prepareChartSource(headers, rows, annotation), rows.length,
        );
        expect(sheet.getRangeByIndexes).toHaveBeenCalledWith(5, 0, 3, 2);
        expect(setFormat).toHaveBeenCalledWith([['@', '@'], ['@', null], ['@', null]]);
        expect(setFormat).toHaveBeenCalledBefore(setValues);
        expect(setValues).toHaveBeenCalledWith([
          ['Category', 'base_amount'],
          ['0042', 23332917.8],
          ['2024-01-15', 23055047.22],
        ]);
        expect(sheet.charts.add).toHaveBeenCalledWith('Pie', range, 'Columns');
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });

  describe('buildAnnotationFromCitations (Bug-9737)', () => {
    it('builds measures and dimensions keyed by technical name from citation kind', () => {
      const annotation = buildAnnotationFromCitations([
        { kind: 'measure', name: 'base_amount', display_name: 'base amount' },
        { kind: 'dimension', name: 'account_type', display_name: 'account type' },
      ]);
      expect(annotation).toEqual({
        measures: { base_amount: { title: 'base amount', type: 'measure' } },
        dimensions: { account_type: { title: 'account type', type: 'dimension' } },
      });
    });

    it('returns undefined for null, undefined, or empty citations', () => {
      expect(buildAnnotationFromCitations(null)).toBeUndefined();
      expect(buildAnnotationFromCitations(undefined)).toBeUndefined();
      expect(buildAnnotationFromCitations([])).toBeUndefined();
    });

    it('ignores citation kinds other than measure/dimension', () => {
      const annotation = buildAnnotationFromCitations([
        { kind: 'other', name: 'x', display_name: 'X' },
      ]);
      expect(annotation).toBeUndefined();
    });
  });

  describe('ChartTypeRecommendation type', () => {
    it('all valid chart type strings are accepted', () => {
      const types: ChartTypeRecommendation[] = ['line', 'columnClustered', 'barClustered', 'pie', 'doughnut'];
      expect(types).toHaveLength(5);
    });
  });
});
