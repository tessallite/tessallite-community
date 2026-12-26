import { describe, expect, it } from 'vitest';
import { buildTableDrillMetadata, resultDrillColumns } from '../utils/drillMetadata';
import { withAnswerFormats } from '../utils/excelCharts';
import type { Measure } from '../types/tessallite';

const measures: Measure[] = [
  {
    id: 'c50cbb0c-a620-4443-af34-cd92fde1c5c9',
    name: 'base_amount',
    display_name: 'Base Amount',
    default_agg: 'SUM',
    measure_type: 'standard',
  },
];

describe('buildTableDrillMetadata', () => {
  it('uses the written headers for measure UUIDs, coordinates and formats', () => {
    const annotation = {
      measures: { base_amount: { title: 'Base Amount', type: 'number', format: '$#,##0', worksheet_format: '"$"#,##0' } },
      dimensions: { country_code: { title: 'Country', type: 'string' } },
    };
    const columns = resultDrillColumns(['country_code', 'base_amount'], annotation);
    const metadata = buildTableDrillMetadata(annotation, columns, ['Country', 'Base Amount'], measures);
    expect(metadata.measureColumns).toEqual({ 'Base Amount': measures[0].id });
    expect(metadata.dimensionColumns).toEqual({ Country: 'country_code' });
    expect(metadata.formatTokens).toEqual({ 'Base Amount': '$#,##0' });
    expect(metadata.numberFormats).toEqual({ 'Base Amount': '"$"#,##0' });
  });

  it('takes the formats of an answer over the declared ones, also for a calculated column', () => {
    const annotation = withAnswerFormats(
      { measures: { mixed_amount: { title: 'Mixed', type: 'sum', format: 'currency' } } },
      { annotation: { measures: { mixed_amount: { format: null }, share: { format: 'percent_2dp' } } } } as never,
    );
    const columns = resultDrillColumns(['mixed_amount', 'share'], annotation, { mixed_amount: 'measure' });
    const metadata = buildTableDrillMetadata(annotation, columns, ['mixed_amount', 'share']);
    expect(metadata.formatTokens).toEqual({ share: 'percent_2dp' });
    expect(metadata.measureColumns).toEqual({});
  });

  it('does not write a measure mapping when a UUID cannot be resolved', () => {
    const annotation = { measures: { unknown_amount: { title: 'Unknown Amount', type: 'number' } } };
    const metadata = buildTableDrillMetadata(
      annotation, resultDrillColumns(['unknown_amount'], annotation), ['Unknown Amount'], measures,
    );
    expect(metadata.measureColumns).toEqual({});
  });

  it('does not enable drill when the result leaves a column role unknown', () => {
    const annotation = {
      measures: { base_amount: { title: 'Base Amount', type: 'number' } },
      dimensions: { country_code: { title: 'Country', type: 'string' } },
    };
    const columns = resultDrillColumns(['country_code', 'base_amount'], annotation, { base_amount: 'measure' });
    const metadata = buildTableDrillMetadata(annotation, columns, ['Country', 'Base Amount'], measures);
    expect(metadata.measureColumns).toEqual({});
    expect(metadata.dimensionColumns).toEqual({});
  });

  it('treats time dimensions as row-coordinate drill dimensions', () => {
    const annotation = { timeDimensions: { fiscal_year: { title: 'Fiscal Year', type: 'number' } } };
    const metadata = buildTableDrillMetadata(
      annotation, resultDrillColumns(['fiscal_year'], annotation), ['Fiscal Year'], measures,
    );
    expect(metadata.dimensionColumns).toEqual({ 'Fiscal Year': 'fiscal_year' });
  });
});
