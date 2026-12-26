import { describe, it, expect } from 'vitest';
import { parseVisualArtifact } from '@tessallite/shared-ui';
import { buildAgentChartPlan } from '../utils/agentChartPlan';

// Artifacts exactly as the agent service ships them in `rendered_output`
// (`charts/renderer.py::render_visual_artifact`): the pane and the sheet
// chart read the same payload.
function artifact(chart_type: string | null, columns: string[], rows: Record<string, unknown>[], decimal_columns?: string[]) {
  return JSON.stringify({ kind: 'tessallite.visual.v1', renderer: 'echarts', chart_type, columns, rows, decimal_columns });
}

describe('buildAgentChartPlan: Excel chart from the agent visual artifact', () => {
  it('trend broken by a category (multi_line, long rows): period on X, one column per series member', () => {
    // Shaped rows: the server already joined year+month into `period` and
    // dropped the helper columns; values arrive as strings.
    const rows = [
      { period: '2025-09', city_name: 'London', base_amount: '10.5' },
      { period: '2025-09', city_name: 'Paris', base_amount: '7' },
      { period: '2025-10', city_name: 'London', base_amount: '11' },
      { period: '2025-10', city_name: 'Paris', base_amount: '8.25' },
    ];
    const plan = buildAgentChartPlan(parseVisualArtifact(artifact('multi_line', ['period', 'city_name', 'base_amount'], rows, ['base_amount'])));

    expect(plan).not.toBeNull();
    expect(plan!.chartType).toBe('line');
    expect(plan!.headers).toEqual(['period', 'London', 'Paris']);
    expect(plan!.rows).toEqual([
      ['2025-09', 10.5, 7],
      ['2025-10', 11, 8.25],
    ]);
    expect(plan!.categoryAxisTitle).toBe('period');
    expect(plan!.valueAxisTitle).toBe('base_amount');
  });

  it('a missing series member leaves an empty cell, never a fabricated zero', () => {
    const rows = [
      { period: '2025-09', city_name: 'London', base_amount: 1 },
      { period: '2025-10', city_name: 'Paris', base_amount: 2 },
    ];
    const plan = buildAgentChartPlan(parseVisualArtifact(artifact('multi_line', ['period', 'city_name', 'base_amount'], rows)));
    expect(plan!.rows).toEqual([['2025-09', 1, ''], ['2025-10', '', 2]]);
  });

  it('stacked_bar with three columns pivots like the pane and maps to stacked columns', () => {
    const rows = [
      { account_type: 'CREDIT', channel_name: 'web', base_amount: 3 },
      { account_type: 'CREDIT', channel_name: 'app', base_amount: 4 },
    ];
    const plan = buildAgentChartPlan(parseVisualArtifact(artifact('stacked_bar', ['account_type', 'channel_name', 'base_amount'], rows)));
    expect(plan!.chartType).toBe('columnStacked');
    expect(plan!.headers).toEqual(['account_type', 'web', 'app']);
    expect(plan!.rows).toEqual([['CREDIT', 3, 4]]);
  });

  it('wide charts keep returned categories and blank missing aliases alongside all numeric series', () => {
    const rows: Record<string, unknown>[] = [
      { valueOf: 2025, constructor: '100', transaction_count: 7 },
      { valueOf: false, constructor: '120', transaction_count: 9 },
      { transaction_count: 10 },
    ];
    const plan = buildAgentChartPlan(parseVisualArtifact(artifact('line', ['valueOf', 'constructor', 'transaction_count'], rows, ['constructor'])));
    expect(plan!.chartType).toBe('line');
    expect(plan!.headers).toEqual(['valueOf', 'constructor', 'transaction_count']);
    expect(plan!.rows).toEqual([[2025, 100, 7], [false, 120, 9], ['—', '', 10]]);
    expect(plan!.plotRows).toEqual([['2025', 100, 7], ['false', 120, 9], ['—', '', 10]]);
    expect(plan!.valueAxisTitle).toBe('constructor / transaction_count');
  });

  it('bar / h_bar / grouped_bar map to Excel column and bar charts', () => {
    const rows = [{ city_name: 'London', base_amount: 5 }];
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('bar', ['city_name', 'base_amount'], rows)))!.chartType).toBe('columnClustered');
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('grouped_bar', ['city_name', 'base_amount'], rows)))!.chartType).toBe('columnClustered');
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('h_bar', ['city_name', 'base_amount'], rows)))!.chartType).toBe('barClustered');
  });

  it('pie: label column and first numeric column', () => {
    const rows = [
      { account_type: 'CREDIT', base_amount: '60' },
      { account_type: 'LOAN', base_amount: '40' },
    ];
    const plan = buildAgentChartPlan(parseVisualArtifact(artifact('pie', ['account_type', 'base_amount'], rows, ['base_amount'])));
    expect(plan!.chartType).toBe('pie');
    expect(plan!.headers).toEqual(['account_type', 'base_amount']);
    expect(plan!.rows).toEqual([['CREDIT', 60], ['LOAN', 40]]);
  });

  it('does not insert a pie chart with a missing measure', () => {
    const rows = [{ region: 'A', amount: 60 }, { region: 'B', amount: null }];
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('pie', ['region', 'amount'], rows)))).toBeNull();
  });

  it.each(['bar', 'h_bar', 'line', 'grouped_bar', 'stacked_bar', 'multi_line_wide', 'pie'])(
    'displays distinct categories in both %s blocks and leaves the artifact rows intact', chartType => {
      const exact = '9007199254740993';
      const rows = [
        { region: 'NULL', amount: 1 },
        { region: null, amount: 2 },
        { region: '', amount: 3 },
        { region: exact, amount: 4 },
        { region: exact, amount: 5 },
      ];
      const labels = ['"NULL"', 'NULL', '""', exact, `"${exact}"`];
      const parsed = parseVisualArtifact(JSON.stringify({
        kind: 'tessallite.visual.v1', renderer: 'echarts', chart_type: chartType,
        columns: ['region', 'amount'], rows,
        chart_members: { region: labels.map((label, index) => ({ key: String(index), label })) },
      }));
      const plan = buildAgentChartPlan(parsed);

      expect(plan?.plotRows).toEqual(labels.map((label, index) => [label, index + 1]));
      expect(plan?.rows).toEqual(labels.map((label, index) => [label, index + 1]));
      expect(parsed?.rows).toEqual(rows);
    },
  );

  it('no chart when the agent produced none: table-only, kpi, empty rows, no artifact, unknown type', () => {
    const rows = [{ x: 'a', y: 1 }];
    expect(buildAgentChartPlan(parseVisualArtifact(artifact(null, ['x', 'y'], rows)))).toBeNull();
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('kpi', ['y'], [{ y: 1 }])))).toBeNull();
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('bar', ['x', 'y'], [])))).toBeNull();
    expect(buildAgentChartPlan(parseVisualArtifact('<div>legacy html</div>'))).toBeNull();
    expect(buildAgentChartPlan(parseVisualArtifact(null))).toBeNull();
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('heatmap', ['x', 'y'], rows)))).toBeNull();
  });

  it('a chart type with no numeric series yields no chart rather than a wrong one', () => {
    const rows = [{ x: 'a', label: 'b' }];
    expect(buildAgentChartPlan(parseVisualArtifact(artifact('bar', ['x', 'label'], rows)))).toBeNull();
  });

  it('plots exact decimal columns and leaves similar-looking labels and text out of the series', () => {
    const rows = [{ label: '0012', amount: '1200.50', code: '123456789012345678', unit: '$1,200', rate: '12%' }];
    const parsed = parseVisualArtifact(artifact('bar', Object.keys(rows[0]), rows, ['amount']));
    const plan = buildAgentChartPlan(parsed);
    expect(plan!.headers).toEqual(['label', 'amount']);
    expect(plan!.rows).toEqual([['0012', 1200.5]]);
    expect(parsed!.rows).toEqual(rows);
  });

  it('refuses a long-series chart plan when rows collide on axis and series without extra governed dimensions', () => {
    const colliding = parseVisualArtifact(artifact('multi_line', ['period', 'region', 'amount'], [
      { period: 'Jan', region: 'North', amount: 100 },
      { period: 'Jan', region: 'North', amount: 250 },
    ]));
    expect(buildAgentChartPlan(colliding)).toBeNull();
  });

  it('preserves full series identity in a long-series chart plan when extra governed dimensions distinguish rows', () => {
    const disambiguated = parseVisualArtifact(JSON.stringify({
      kind: 'tessallite.visual.v1',
      renderer: 'echarts',
      chart_type: 'stacked_bar',
      binding: { x: 'period', series: 'region', y: 'amount' },
      columns: ['period', 'region', 'amount'],
      rows: [
        { period: 'Jan', region: 'North', amount: 100 },
        { period: 'Jan', region: 'North', amount: 250 },
      ],
      table_columns: ['period', 'region', 'channel', 'amount'],
      table_rows: [
        { period: 'Jan', region: 'North', channel: 'Online', amount: 100 },
        { period: 'Jan', region: 'North', channel: 'Retail', amount: 250 },
      ],
      column_roles: {
        period: 'dimension',
        region: 'dimension',
        channel: 'dimension',
        amount: 'measure',
      },
    }));
    const plan = buildAgentChartPlan(disambiguated);
    expect(plan).not.toBeNull();
    expect(plan!.headers).toEqual(['period', 'North - Online', 'North - Retail']);
    expect(plan!.rows).toEqual([['Jan', 100, 250]]);
  });
});
