/**
 * Bug-6701 — the Report Builder "Add KPI" action (KpiCard's "+" icon, and
 * clicking an unchecked KPI row) must always reach the parent's
 * onAddKpiToValues handler with the full KPI object, for EVERY kpi shape --
 * including a custom/expression KPI with no value_measure_id (kpi_type
 * "custom" in the model; every KPI in the acme-demo seed is this shape).
 *
 * These tests pin the CHILD wiring (KpiLibrary -> KpiCard -> onAddToValues).
 * The parent-side decision of WHAT to do with a value_measure_id-less KPI
 * (route to the KPI-native formula insert instead of staging a pivot value)
 * is covered separately by zoneQuery.test.ts's planKpiZoneAdd suite -- that
 * pure function is what previously did nothing for this exact shape.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import '@testing-library/jest-dom/vitest';
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react';
import KpiLibrary from '../components/ReportBuilder/KpiLibrary';
import KpiPanel from '../components/KpiPanel/KpiPanel';
import { ToastProvider, ToastViewport } from '../components/Toast/ToastProvider';
import { apiClient } from '../api/client';
import type { Kpi } from '../types/tessallite';
import type { KpiInsertMode } from '../components/ReportBuilder/KpiCard';
import { EXCEL_NA_ERROR } from '../utils/dataTypes';
import { strings } from '../i18n/strings';
import { CssBaseline } from '@mui/material';
import { ThemeProvider } from '@mui/material/styles';
import { theme } from '../theme';

function makeKpi(overrides: Partial<Kpi>): Kpi {
  return {
    id: 'kpi-1',
    name: 'net_margin_kpi',
    display_name: 'Net Margin',
    description: null,
    display_folder: null,
    value_measure_id: null,
    goal_measure_id: null,
    target_type: null,
    target_value: null,
    status_expression: null,
    status_graphic: 'Traffic Light',
    trend_graphic: 'Standard Arrow',
    weight: null,
    parent_kpi_id: null,
    certification_status: 'draft',
    replacement_id: null,
    owner_user_id: null,
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  };
}

function renderLibrary(
  kpi: Kpi,
  onAddKpiToValues = vi.fn(),
  overrides: {
    selectedKpiIds?: string[];
    onInsertKpi?: (kpi: Kpi, mode: KpiInsertMode) => void;
    onToggleKpi?: (kpi: Kpi) => void;
    onToggleExpanded?: () => void;
    expanded?: boolean;
  } = {},
) {
  render(
    <KpiLibrary
      kpis={[kpi]}
      measures={[]}
      projectId="proj-1"
      modelId="model-1"
      personaId={null}
      searchQuery=""
      onInsertKpi={overrides.onInsertKpi}
      selectedKpiIds={overrides.selectedKpiIds ?? []}
      onToggleKpi={overrides.onToggleKpi ?? vi.fn()}
      onAddKpiToValues={onAddKpiToValues}
      expanded={overrides.expanded ?? true}
      onToggleExpanded={overrides.onToggleExpanded ?? vi.fn()}
    />,
  );
  return onAddKpiToValues;
}

describe('KpiLibrary "Add KPI" wiring (Bug-6701)', () => {
  it('invokes onAddKpiToValues with the KPI when a custom/expression KPI (no value_measure_id) is added via the "+" icon', () => {
    const kpi = makeKpi({ value_measure_id: null, goal_measure_id: null });
    const onAddKpiToValues = renderLibrary(kpi);

    // Bug-6708: the control must be a REAL button (focusable, Enter/Space
    // activatable, accessibly named per KPI) -- it was a bare clickable span,
    // unreachable for keyboard and screen-reader users.
    fireEvent.click(screen.getByRole('button', { name: 'Add KPI Net Margin value to report' }));

    expect(onAddKpiToValues).toHaveBeenCalledTimes(1);
    expect(onAddKpiToValues).toHaveBeenCalledWith(kpi);
  });

  it('invokes onAddKpiToValues with the KPI when a custom/expression KPI row itself is clicked (unchecked row shortcut)', () => {
    const kpi = makeKpi({ value_measure_id: null, goal_measure_id: null });
    const onAddKpiToValues = renderLibrary(kpi);

    fireEvent.click(screen.getByText('Net Margin'));

    expect(onAddKpiToValues).toHaveBeenCalledTimes(1);
    expect(onAddKpiToValues).toHaveBeenCalledWith(kpi);
  });

  it('also invokes onAddKpiToValues for a measure-backed KPI (regression guard: the fix must not break the working shape)', () => {
    const kpi = makeKpi({ value_measure_id: 'm-value', goal_measure_id: null });
    const onAddKpiToValues = renderLibrary(kpi);

    fireEvent.click(screen.getByRole('button', { name: 'Add KPI Net Margin value to report' }));

    expect(onAddKpiToValues).toHaveBeenCalledTimes(1);
    expect(onAddKpiToValues).toHaveBeenCalledWith(kpi);
  });
});

/**
 * Bug-6710 — the controls Bug-6708 made keyboard-operable must actually be
 * REACHABLE by keyboard: the section expander and the staged-KPI removal
 * were both mouse-only (a plain clickable Box / a row-click with the icon
 * cluster hidden).
 */
describe('KpiLibrary keyboard reachability (Bug-6710)', () => {
  it('exposes the section expand/collapse as a real button with expanded state', () => {
    const kpi = makeKpi({});
    const onToggleExpanded = vi.fn();
    renderLibrary(kpi, vi.fn(), { expanded: false, onToggleExpanded });

    const toggle = screen.getByRole('button', { name: 'Expand the KPIs section' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    expect(onToggleExpanded).toHaveBeenCalledTimes(1);
  });

  it('exposes a per-KPI remove button when the KPI is staged (checked) instead of hiding all controls', () => {
    const kpi = makeKpi({ value_measure_id: 'm-value' });
    const onToggleKpi = vi.fn();
    renderLibrary(kpi, vi.fn(), {
      selectedKpiIds: [kpi.id],
      onToggleKpi,
    });

    fireEvent.click(screen.getByRole('button', { name: 'Remove KPI Net Margin value from report' }));
    expect(onToggleKpi).toHaveBeenCalledTimes(1);
    expect(onToggleKpi).toHaveBeenCalledWith(kpi);
  });
});
afterEach(() => vi.restoreAllMocks());

it('offers the evaluated trend from the card insert menu', async () => {
  vi.spyOn(apiClient, 'post').mockResolvedValue({ trend: 0, trend_label: 'Stable' });
  const kpi = makeKpi({});
  const onInsertKpi = vi.fn();
  renderLibrary(kpi, vi.fn(), { onInsertKpi });
  fireEvent.click(screen.getByRole('button', { name: 'Insert options for Net Margin' }));
  expect(await screen.findByText(`${kpi.name}_trend:`, { exact: false })).toBeInTheDocument();
  fireEvent.click(await screen.findByText(strings.kpiCard.insertTrend));
  expect(onInsertKpi).toHaveBeenCalledWith(kpi, 'trend_only');
});

it('reports a rejected evaluation and retries when details reopen', async () => {
  vi.spyOn(apiClient, 'post').mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ formatted_value: '42.50' });
  renderLibrary(makeKpi({}));
  const toggle = screen.getByRole('button', { name: /Show details.*Net Margin/ });
  fireEvent.click(toggle);
  expect(await screen.findByRole('alert')).toHaveTextContent(strings.kpiCard.evaluationFailed);
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  expect(await screen.findByText('42.50')).toBeVisible();
  expect(screen.queryByRole('alert')).toBeNull();
});

it.each([
  ['Target query failed', null],
  ['A composite input could not be calculated', 'degraded'],
  [null, null],
])('shows the evaluation warning alongside the scored band in KPI details (%s)', async (reason, compositeStatus) => {
  vi.spyOn(apiClient, 'post').mockResolvedValue({
    value: '25', formatted_value: '25.00', status: 1, status_label: 'On Track',
    evaluation_failed: true, evaluation_failure_reason: reason, composite_status: compositeStatus,
  });
  renderLibrary(makeKpi({}));

  fireEvent.click(screen.getByRole('button', { name: /Show details.*Net Margin/ }));

  const warning = await screen.findByRole('alert');
  expect(warning).toHaveTextContent(reason ?? strings.kpiCard.evaluationFailed);
  expect(screen.getByText('On Track')).toBeVisible();
  expect(screen.getByText('25.00')).toBeVisible();
});

it('shows returned KPI verdicts without calling an evaluated value unevaluated', async () => {
  const verdicts = [
    { id: 'good', status: 1, status_label: 'Good', formatted_value: '51.25' },
    { id: 'warning', status: 0, status_label: 'Warning', formatted_value: '42.50' },
    { id: 'poor', status: -1, status_label: 'Poor', formatted_value: '33.75' },
    // A band without a status shows its own label and colour (Bug-13727).
    { id: 'custom', status: null, status_label: 'Poor weather', status_color: '#7b1fa2', formatted_value: '61.00' },
    { id: 'unavailable', status: null, status_label: null, formatted_value: '24.00' },
    { id: 'zero', status: null, status_label: null, formatted_value: '0.00' },
  ];
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis')
      ? verdicts.map(({ id }) => makeKpi({ id, name: id, display_name: `KPI ${id}` }))
      : []
  ) as never);
  vi.spyOn(apiClient, 'post').mockResolvedValue({ results: verdicts.map(verdict => ({
    ...verdict, kpi_id: verdict.id, value: Number(verdict.formatted_value),
    goal: null, formatted_goal: null, trend: null, trend_label: null,
  })) } as never);

  render(<KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
    onInsertTable={vi.fn()} onInsertChart={vi.fn()} onInsertScorecard={vi.fn()} />);

  for (const verdict of verdicts) {
    const name = await screen.findByText(`KPI ${verdict.id}`);
    const row = within(name.parentElement!);
    if (verdict.status_label) {
      expect(row.getByText(verdict.status_label)).toBeDefined();
    }
    expect(row.queryByText(strings.kpiPanel.notEvaluated)).toBeNull();
    expect(row.getByText(verdict.formatted_value)).toBeDefined();
    if (verdict.status_color) {
      expect(row.getByText(verdict.formatted_value)).toHaveStyle({ color: verdict.status_color });
    }
  }
});

it('keeps a degraded KPI warning in the pane and the inserted table', async () => {
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis') ? [makeKpi({})] : []
  ) as never);
  vi.spyOn(apiClient, 'post').mockResolvedValue({ results: [{
    kpi_id: 'kpi-1', value: '25', formatted_value: '25.00', status: 1, status_label: 'On Track',
    evaluation_failed: true, evaluation_failure_reason: 'A composite input failed',
  }] });
  const onInsertTable = vi.fn();
  const onInsertScorecard = vi.fn();
  render(<KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
    onInsertTable={onInsertTable} onInsertChart={vi.fn()} onInsertScorecard={onInsertScorecard} />);

  expect(await screen.findByRole('alert')).toHaveTextContent('A composite input failed');
  expect(screen.getByText('On Track')).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: strings.kpiPanel.insertTableTitle }));
  expect(onInsertTable).toHaveBeenCalledWith(
    ['KPI', 'Value', 'Goal', 'Status', 'net_margin_kpi_trend'],
    [['Net Margin', '25.00', '', 'On Track · A composite input failed', EXCEL_NA_ERROR]],
  );
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: strings.kpiPanel.insertAllScorecard }));
  });
  expect(onInsertScorecard).not.toHaveBeenCalled();
});

it('refuses withheld KPI table and scorecard inserts while keeping null-data KPIs distinct', async () => {
  const validKpi = makeKpi({ id: 'kpi-valid', name: 'revenue', display_name: 'Revenue' });
  const withheldKpi = makeKpi({ id: 'kpi-withheld', name: 'secret_margin', display_name: 'Secret Margin' });
  const emptyKpi = makeKpi({ id: 'kpi-empty', name: 'empty_metric', display_name: 'Empty Metric' });
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis') ? [validKpi, withheldKpi, emptyKpi] : []
  ) as never);
  const postSpy = vi.spyOn(apiClient, 'post').mockResolvedValue({
    results: [
      {
        kpi_id: validKpi.id, withheld: false, evaluation_failed: false,
        value: 100, formatted_value: '100', goal: 90, formatted_goal: '90',
        status: 1, status_label: 'On Track', trend: 1, trend_label: 'Improving',
      },
      {
        kpi_id: withheldKpi.id, withheld: true, evaluation_failed: false,
        value: null, formatted_value: null, goal: null, formatted_goal: null,
        status: null, status_label: null, trend: null, trend_label: null,
      },
      {
        kpi_id: emptyKpi.id, withheld: false, evaluation_failed: false,
        value: null, formatted_value: null, goal: null, formatted_goal: null,
        status: null, status_label: null, trend: null, trend_label: null,
      },
    ],
  } as never);
  const onInsertTable = vi.fn().mockResolvedValue({ address: 'A1', postStepWarning: false });
  const onInsertScorecard = vi.fn().mockResolvedValue('A1');
  render(
    <ToastProvider>
      <ToastViewport />
      <KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
        onInsertTable={onInsertTable} onInsertChart={vi.fn()} onInsertScorecard={onInsertScorecard} />
    </ToastProvider>,
  );

  const withheldRow = within((await screen.findByText('Secret Margin')).parentElement!);
  expect(withheldRow.getByText(strings.kpiCard.unavailable)).toBeVisible();
  expect(withheldRow.queryByText(strings.kpiPanel.notEvaluated)).toBeNull();

  const emptyRow = within(screen.getByText('Empty Metric').parentElement!);
  expect(emptyRow.getByText(strings.kpiPanel.notEvaluated)).toBeVisible();

  await act(async () => {
    fireEvent.click(withheldRow.getByRole('button', { name: strings.kpiPanel.insertTableTitle }));
  });
  expect(onInsertTable).not.toHaveBeenCalled();
  expect(screen.getByTestId('toast-message')).toHaveTextContent(strings.kpiCard.unavailable);

  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: strings.kpiPanel.insertAllScorecard }));
  });
  expect(onInsertScorecard).not.toHaveBeenCalled();
  expect(postSpy.mock.calls.filter(([path]) => String(path).includes('/usage'))).toHaveLength(0);

  await act(async () => {
    fireEvent.click(emptyRow.getByRole('button', { name: strings.kpiPanel.insertTableTitle }));
  });
  expect(onInsertTable).toHaveBeenCalledWith(
    ['KPI', 'Value', 'Goal', 'Status', 'empty_metric_trend'],
    [['Empty Metric', '', '', '', EXCEL_NA_ERROR]],
  );
});

it('says "not evaluated" once on a KPI row the service returned no value for (Bug-11533)', async () => {
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis') ? [makeKpi({ id: 'empty', name: 'empty', display_name: 'KPI empty' })] : []
  ) as never);
  vi.spyOn(apiClient, 'post').mockResolvedValue({ results: [{
    kpi_id: 'empty', status: null, status_label: null, value: null, formatted_value: null,
    goal: null, formatted_goal: null, trend: null, trend_label: null,
  }] } as never);

  render(<KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
    onInsertTable={vi.fn()} onInsertChart={vi.fn()} onInsertScorecard={vi.fn()} />);

  const row = within((await screen.findByText('KPI empty')).parentElement!);
  await waitFor(() => expect(row.getAllByText(strings.kpiPanel.notEvaluated)).toHaveLength(1));
});

it('shows the service reason instead of "not evaluated" on a KPI row with no value (Bug-11566)', async () => {
  const reasons = [
    { id: 'failed', status_label: 'Evaluation failed — check KPI expression and model scope' },
    { id: 'restricted', status_label: 'Restricted by row security', row_security_restricted: true },
  ];
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis')
      ? reasons.map(({ id }) => makeKpi({ id, name: id, display_name: `KPI ${id}` }))
      : []
  ) as never);
  vi.spyOn(apiClient, 'post').mockResolvedValue({ results: reasons.map(reason => ({
    ...reason, kpi_id: reason.id, status: null, value: null, formatted_value: null,
    goal: null, formatted_goal: null, trend: null, trend_label: null,
  })) } as never);

  render(<KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
    onInsertTable={vi.fn()} onInsertChart={vi.fn()} onInsertScorecard={vi.fn()} />);

  for (const reason of reasons) {
    const row = within((await screen.findByText(`KPI ${reason.id}`)).parentElement!);
    const label = await row.findByText(reason.status_label);
    expect(label.getAttribute('title')).toBe(reason.status_label);
    expect(row.queryByText(strings.kpiPanel.notEvaluated)).toBeNull();
  }
});

it('keeps the name above a long verdict and inserts usable in a 320px KPI pane (Bug-11478, Bug-11869)', async () => {
  const longLabel = 'Significantly above the regional stretch target for the current fiscal quarter';
  const displayName = 'Net Margin';
  vi.spyOn(apiClient, 'get').mockImplementation(async path => (
    String(path).includes('/kpis')
      ? [makeKpi({ id: 'long', name: 'long', display_name: displayName, certification_status: 'certified' })]
      : []
  ) as never);
  vi.spyOn(apiClient, 'post').mockResolvedValue({ results: [{
    kpi_id: 'long', status: 1, status_label: longLabel, value: 12345.67, formatted_value: '12,345.67',
    goal: 10000, formatted_goal: '10,000.00', trend: 1, trend_label: 'Improving',
  }] } as never);

  const onInsertTable = vi.fn().mockResolvedValue({ address: 'A1', postStepWarning: false });
  const onInsertChart = vi.fn().mockResolvedValue('Chart1');
  const { container } = render(<ThemeProvider theme={theme}>
    <CssBaseline />
    <div style={{ width: 320 }}>
      <KpiPanel projectId="project" modelId="model" connectionName="Tessallite"
        onInsertTable={onInsertTable} onInsertChart={onInsertChart} onInsertScorecard={vi.fn()} />
    </div>
  </ThemeProvider>);

  const name = await screen.findByText(displayName);
  const row = within(name.parentElement!);
  const verdict = await row.findByText(longLabel);
  expect(getComputedStyle(container.querySelector('div')!).width).toBe('320px');
  expect(name.getAttribute('title')).toBe(displayName);
  expect(verdict.getAttribute('title')).toBe(longLabel);
  const style = getComputedStyle(verdict);
  expect(style.textOverflow).toBe('ellipsis');
  expect(style.whiteSpace).toBe('nowrap');
  expect(style.flexShrink).not.toBe('0');
  // jsdom has no layout engine: assert the rendered line-break contract, not
  // mocked DOM rectangles. The amounts/verdict cannot consume the name's line.
  expect(getComputedStyle(name.parentElement!).flexWrap).toBe('wrap');
  const lineBreak = Array.from(name.parentElement!.children)
    .find(child => getComputedStyle(child).flexBasis === '100%');
  expect(lineBreak).toBeDefined();
  expect(name.compareDocumentPosition(lineBreak!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(lineBreak!.compareDocumentPosition(verdict) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(row.getByText(strings.kpiCard.chipCertified)).toBeDefined();
  expect(row.getByText('12,345.67')).toBeDefined();
  expect(row.getByText('/ 10,000.00')).toBeDefined();
  expect(row.getByText('↑')).toBeDefined();

  const table = row.getByRole('button', { name: strings.kpiPanel.insertTableTitle }) as HTMLButtonElement;
  const chart = row.getByRole('button', { name: strings.kpiPanel.insertChartTitle }) as HTMLButtonElement;
  expect(table.disabled).toBe(false);
  expect(chart.disabled).toBe(false);
  fireEvent.click(table);
  fireEvent.click(chart);
  await waitFor(() => {
    expect(onInsertTable).toHaveBeenCalledWith(
      ['KPI', 'Value', 'Goal', 'Status', 'long_trend'],
      [[displayName, '12,345.67', '10,000.00', longLabel, 1]],
    );
    expect(onInsertChart).toHaveBeenCalledWith([strings.kpiPanel.metric, displayName], [
      [strings.kpiPanel.currentLabel, 12345.67], [strings.kpiPanel.targetLabel, 10000],
    ]);
  });
});

it('re-evaluates an open KPI card in the selected group and ignores its previous group value', async () => {
  let complete!: (result: unknown) => void;
  const post = vi.spyOn(apiClient,'post')
    .mockImplementationOnce(()=>new Promise(resolve=>{complete=resolve;}))
    .mockResolvedValueOnce({formatted_value:'CURRENT GROUP VALUE'} as never);
  const props = {kpis:[makeKpi({})],measures:[],projectId:'project',modelId:'model',personaId:'persona',
    searchQuery:'',selectedKpiIds:[],onToggleKpi:vi.fn(),onAddKpiToValues:vi.fn(),
    expanded:true,onToggleExpanded:vi.fn()};
  const {rerender}=render(<KpiLibrary {...props} scope={{factGroupId:'g1'}} />);
  fireEvent.click(screen.getByRole('button',{name:/Show details.*Net Margin/}));
  await waitFor(()=>expect(complete).toBeDefined());
  rerender(<KpiLibrary {...props} scope={{factGroupId:'g2'}} />);
  expect(await screen.findByText('CURRENT GROUP VALUE')).toBeDefined();
  await act(async()=>{complete({formatted_value:'OLD GROUP VALUE'});});
  expect(screen.queryByText('OLD GROUP VALUE')).toBeNull();
  expect(post.mock.calls.map(([path])=>new URL(String(path),'https://example.com').searchParams.get('fact_group_id')))
    .toEqual(['g1','g2']);
});
