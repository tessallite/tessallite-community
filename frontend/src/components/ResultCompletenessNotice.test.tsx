import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import sharedChatMessages from '../i18n/en/shared-chat.json';
import { ChatProvider } from '../../../shared-ui/src/providers/ChatProvider';
import { ResultCompletenessNotice, displayedResultRows } from '../../../shared-ui/src/components/ResultCompletenessNotice';
import type { AgentChatAdapter } from '../../../shared-ui/src/types/adapter';
import type { ResultMeta } from '../../../shared-ui/src/types/turn';

const adapter = {} as AgentChatAdapter;
const t = (key: string, vars?: Record<string, string | number>) => {
  let text = (sharedChatMessages as Record<string, string>)[key] ?? key;
  for (const [name, value] of Object.entries(vars ?? {})) {
    text = text.replace(`{{${name}}}`, String(value));
  }
  return text;
};

function renderNotice(meta: ResultMeta, rowsInPayload: number) {
  return render(
    <ChatProvider adapter={adapter} t={t} projectId="project-1" config={null}>
      <ResultCompletenessNotice
        resultMeta={meta}
        rowsInPayload={rowsInPayload}
      />
    </ChatProvider>,
  );
}

const base: ResultMeta = {
  version: 1,
  result_id: 'result-1',
  completeness: 'partial',
  overflow: true,
  reasons: ['query_row_limit'],
  rows_returned: 1000,
  effective_row_limit: 1000,
  limit_source: 'system_default',
  user_requested_limit: null,
  total_rows: null,
  total_rows_lower_bound: 1001,
};

describe('ResultCompletenessNotice', () => {
  it('renders a persistent partial-result notice for a sampled partial answer', () => {
    renderNotice(base, 50);
    expect(
      screen.getByText(/Partial result: showing 50 of 1000 returned rows/i),
    ).toBeTruthy();
  });

  it('distinguishes a complete result preview from semantic truncation', () => {
    renderNotice({
      ...base,
      completeness: 'complete',
      overflow: false,
      reasons: [],
      rows_returned: 182,
      total_rows: 182,
      total_rows_lower_bound: 182,
    }, 50);
    expect(screen.getByText(/Preview: showing 50 of 182 result rows/i)).toBeTruthy();
    expect(screen.queryByText(/Partial result/i)).toBeNull();
  });

  // Bug-10171 follow-up (native check 2026-09-23): the table showed the
  // visual artifact's 100 rows while the notice counted a 50-row payload
  // preview and said "showing 50 of 100".
  it('counts the rows the turn displays, preferring the visual artifact rows', () => {
    const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ id: i }));
    expect(displayedResultRows(rows(100), rows(50))).toHaveLength(100);
    expect(displayedResultRows([], rows(50))).toHaveLength(50);
    expect(displayedResultRows(undefined, [])).toBeUndefined();
  });

  it.each([1, 100])('states the displayed count and lower bound for %i returned rows', (count) => {
    renderNotice({
      ...base,
      rows_returned: count,
      effective_row_limit: count,
      total_rows_lower_bound: count + 1,
    }, count);
    expect(
      screen.getByText(`Partial result: rows shown: ${count}. Total rows: at least ${count + 1}.`, { exact: false }),
    ).toBeTruthy();
  });

  it('shows no notice for a fully delivered complete result', () => {
    const { container } = renderNotice({
      ...base,
      completeness: 'complete',
      overflow: false,
      reasons: [],
      rows_returned: 10,
      total_rows: 10,
      total_rows_lower_bound: 10,
    }, 10);
    expect(container).toBeEmptyDOMElement();
  });
});
