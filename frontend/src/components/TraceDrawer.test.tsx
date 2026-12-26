import { fireEvent, render, screen, within } from '@testing-library/react';
import { ThemeProvider, createTheme } from '@mui/material';
import { describe, expect, it, vi } from 'vitest';
import sharedChatMessages from '../i18n/en/shared-chat.json';
import { ChatProvider } from '../../../shared-ui/src/providers/ChatProvider';
import { TraceDrawer } from '../../../shared-ui/src/components/TraceDrawer';
import type { AgentChatAdapter } from '../../../shared-ui/src/types/adapter';
import type { TurnResponse } from '../../../shared-ui/src/types/turn';

const adapter = {} as AgentChatAdapter;
const t = (key: string, vars?: Record<string, string | number>) => {
  let text = (sharedChatMessages as Record<string, string>)[key] ?? key;
  for (const [name, value] of Object.entries(vars ?? {})) {
    text = text.replace(`{{${name}}}`, String(value));
  }
  return text;
};
const theme = createTheme();
const allVisible = { showThoughtProcess: true, showSemanticQuery: true, showPhysicalQuery: true };

function turn(overrides: Partial<TurnResponse> = {}): TurnResponse {
  return {
    id: 'turn-1', conversation_id: 'conv-1', turn_index: 1, user_message: 'Revenue by region',
    answer_text: 'North leads.', status: 'ok', latency_ms: 840,
    thought_summary: 'Grouped revenue by region.', semantic_query: { measures: ['revenue'] },
    routed_sql: 'SELECT region, SUM(revenue) FROM sales GROUP BY region', route: 'aggregate',
    citations: [
      { kind: 'measure', id: 'm1', name: 'revenue', display_name: 'Revenue', value: 10, definition: null, route_type: 'aggregate', filter_grain: null },
      { kind: 'measure', id: 'm1', name: 'revenue', display_name: 'Revenue', value: 20, definition: null, route_type: 'aggregate', filter_grain: null },
      { kind: 'dimension', id: 'd1', name: 'region', display_name: 'Region', value: 'North', definition: null, route_type: 'aggregate', filter_grain: null },
    ],
    user_feedback: null, judge_verdict: null, judge_reasoning: null, judge_metrics: null,
    guardrail_actions: null, usage_input_tokens: null, usage_output_tokens: null, rendered_output: null,
    llm_plan: null, query_result_rows: null, query_result_sample: null, calculation_steps: null,
    chart_type: null, provider: null, judge_pending: false,
    ...overrides,
  };
}

function drawerTree(value: TurnResponse | null, open: boolean, onClose: () => void, visibility = allVisible) {
  return (
    <ThemeProvider theme={theme}>
      <ChatProvider adapter={adapter} t={t} projectId="project-1" config={null}>
        <TraceDrawer open={open} onClose={onClose} turn={value} visibility={visibility} />
      </ChatProvider>
    </ThemeProvider>
  );
}

function renderDrawer(value: TurnResponse, onClose = vi.fn()) {
  render(drawerTree(value, true, onClose));
  return screen.getByRole('presentation');
}

describe('TraceDrawer', () => {
  it('leads with a plain summary and keeps the technical sections', () => {
    const drawer = renderDrawer(turn({
      result_meta: {
        route_reason: 'Covered the requested grain.', version: 1, result_id: 'one',
        completeness: 'complete', overflow: false, reasons: [], rows_returned: 2,
        effective_row_limit: 100, limit_source: 'system_default', user_requested_limit: null,
        total_rows: 2, total_rows_lower_bound: 2,
      },
    }));
    const text = drawer.textContent ?? '';
    expect(text.indexOf('How this answer was produced')).toBeLessThan(text.indexOf('How I thought about this'));
    expect(screen.getByText('Data from: Aggregate')).toBeInTheDocument();
    expect(screen.getByText(/Covered the requested grain/)).toBeInTheDocument();
    expect(screen.getByText('Measures used: Revenue')).toBeInTheDocument();
    expect(screen.getByText('Dimensions used: Region')).toBeInTheDocument();
    expect(screen.getByText('Time taken: 840 ms')).toBeInTheDocument();
    expect(screen.getByText('Semantic query')).toBeInTheDocument();
    expect(screen.getByText('Physical query')).toBeInTheDocument();
    expect(screen.getByText('Route: Aggregate')).toBeInTheDocument();
  });

  it('keeps same-label fields with distinct IDs and identifies each one', () => {
    const citations = [
      { kind: 'measure' as const, id: 'sales.total', name: 'sales.total', display_name: 'Total', value: 10, definition: null, route_type: 'aggregate', filter_grain: null },
      { kind: 'measure' as const, id: 'orders.total', name: 'orders.total', display_name: 'Total', value: 20, definition: null, route_type: 'aggregate', filter_grain: null },
      { kind: 'measure' as const, id: 'sales.total', name: 'sales.total', display_name: 'Total', value: 10, definition: null, route_type: 'aggregate', filter_grain: null },
    ];
    renderDrawer(turn({ citations }));
    expect(screen.getByText('Measures used: Total (sales.total), Total (orders.total)')).toBeInTheDocument();
  });

  it.each([
    ['source', 'cache_hit', 'No active aggregate covers the requested grain and measures', 'Result cache (original route: Source)'],
    ['source', null, 'No active aggregate covers the requested grain and measures', 'Source'],
    ['composite', null, 'side-by-side governed grand totals', 'Combined queries'],
  ] as const)('reports %s with cache status %s without inferring model count', (route, cache_status, route_reason, label) => {
    const drawer = renderDrawer(turn({
      route, citations: null,
      result_meta: {
        route_reason, cache_status, version: 1, result_id: 'one', completeness: 'complete',
        overflow: false, reasons: [], rows_returned: 1, effective_row_limit: 100,
        limit_source: 'system_default', user_requested_limit: null, total_rows: 1, total_rows_lower_bound: 1,
      },
    }));
    expect(drawer).toHaveTextContent(`Data from: ${label}`);
    expect(drawer).toHaveTextContent(`Route: ${label}`);
    expect(drawer).toHaveTextContent(route_reason);
    expect(drawer).not.toHaveTextContent(/live source|executed live|several models|combined models/i);
    if (!cache_status) expect(drawer).not.toHaveTextContent(/result cache/i);
  });

  it('names the other governed routes in plain words', () => {
    renderDrawer(turn({ route: 'named_query' }));
    expect(screen.getByText('Data from: Named query')).toBeInTheDocument();
  });

  it('shows an unknown route as sent', () => {
    renderDrawer(turn({ route: 'replica' }));
    expect(screen.getByText('Data from: replica')).toBeInTheDocument();
  });

  it('sits above the host top bar and has the standard header controls', () => {
    const onClose = vi.fn();
    const drawer = renderDrawer(turn(), onClose);
    // MUI's drawer layer is theme.zIndex.drawer; the host top bar uses drawer + 1.
    expect(Number(getComputedStyle(drawer).zIndex)).toBe(theme.zIndex.drawer + 2);
    const info = within(drawer).getByRole('button', { name: 'About the answer trace' });
    expect(info).toHaveAccessibleDescription(/how this answer was produced/i);
    fireEvent.click(within(drawer).getByRole('button', { name: 'Close trace' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('opens the information on click, for touch screens without hover', async () => {
    const drawer = renderDrawer(turn());
    fireEvent.click(within(drawer).getByRole('button', { name: 'About the answer trace' }));
    expect(await screen.findByRole('tooltip')).toHaveTextContent(/how this answer was produced/i);
  });

  it('reopens at the standard width after being left expanded', () => {
    const onClose = vi.fn();
    const { rerender } = render(drawerTree(turn(), true, onClose));
    fireEvent.click(screen.getByRole('button', { name: 'Expand panel' }));
    rerender(drawerTree(turn(), false, onClose));
    rerender(drawerTree(turn({ id: 'turn-2' }), true, onClose));
    expect(screen.getByRole('button', { name: 'Expand panel' })).toBeInTheDocument();
  });

  it('closes the information tooltip when the selected trace is cleared', async () => {
    const onClose = vi.fn();
    const { rerender } = render(drawerTree(turn(), true, onClose));
    fireEvent.click(screen.getByRole('button', { name: 'About the answer trace' }));
    expect(await screen.findByRole('tooltip')).toBeInTheDocument();
    rerender(drawerTree(null, false, onClose));
    rerender(drawerTree(turn({ id: 'turn-2' }), true, onClose));
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
  });

  it('does not promise technical sections when all visibility flags are off', () => {
    const hidden = { showThoughtProcess: false, showSemanticQuery: false, showPhysicalQuery: false };
    render(drawerTree(turn(), true, vi.fn(), hidden));
    expect(screen.getByRole('button', { name: 'About the answer trace' })).toHaveAccessibleDescription(/where enabled/i);
    expect(screen.queryByText('How I thought about this')).not.toBeInTheDocument();
    expect(screen.queryByText('Semantic query')).not.toBeInTheDocument();
    expect(screen.queryByText('Physical query')).not.toBeInTheDocument();
  });

  it('expands to the full width and retracts again', () => {
    const drawer = renderDrawer(turn());
    const paper = drawer.querySelector('.MuiDrawer-paper') as HTMLElement;
    expect(getComputedStyle(paper).width).not.toBe('100%');
    fireEvent.click(within(drawer).getByRole('button', { name: 'Expand panel' }));
    expect(getComputedStyle(paper).width).toBe('100%');
    fireEvent.click(within(drawer).getByRole('button', { name: 'Retract panel' }));
    expect(getComputedStyle(paper).width).not.toBe('100%');
  });
});
