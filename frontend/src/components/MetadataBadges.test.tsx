import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { I18nContext, loadLocale, useT } from '../i18n';
import sharedChatMessages from '../i18n/en/shared-chat.json';
import { ChatProvider } from '../../../shared-ui/src/providers/ChatProvider';
import { InlineStepCard } from '../../../shared-ui/src/components/InlineStepCard';
import { MetadataBadges } from '../../../shared-ui/src/components/MetadataBadges';
import type { AgentChatAdapter } from '../../../shared-ui/src/types/adapter';
import type { ResultMeta, TurnResponse } from '../../../shared-ui/src/types/turn';

const adapter = {} as AgentChatAdapter;
function LocalizedChat({ children }: { children: React.ReactNode }) {
  return (
    <ChatProvider adapter={adapter} t={useT()} projectId="project-1" config={null}>
      {children}
    </ChatProvider>
  );
}

const narrowed = (sharedChatMessages as Record<string, string>)['badges.rowSecurityNarrowed'];

function renderBadges(meta: Partial<ResultMeta>, compact: boolean, status = 'ok', route = 'source') {
  const turn = { status, route, result_meta: meta } as unknown as TurnResponse;
  return render(
    <LocalizedChat>
      <MetadataBadges turn={turn} compact={compact} />
    </LocalizedChat>,
  );
}

describe('MetadataBadges', () => {
  describe.each([false, true])('compact=%s', (compact) => {
    async function renderCounts(locale: string, result: number, step: number) {
      const turn = { query_result_rows: result } as TurnResponse;
      render(
        <I18nContext.Provider value={await loadLocale(locale)}>
          <LocalizedChat>
            <MetadataBadges turn={turn} compact={compact} />
            <InlineStepCard steps={[{ step_number: 1, status: 'complete', row_count: step }]} compact={compact} />
          </LocalizedChat>
        </I18nContext.Provider>,
      );
    }

    it('shows a single row for the answer and its step', async () => {
      await renderCounts('en', 1, 1);
      expect(screen.getAllByText('1 row')).toHaveLength(2);
    });

    it('selects Arabic few and dual forms independently', async () => {
      await renderCounts('ar', 3, 2);
      expect(screen.getByText('3 صفوف')).toBeVisible();
      expect(screen.getByText('صفان (2)')).toBeVisible();
    });

    it('uses the French singular for zero rows', async () => {
      await renderCounts('fr', 0, 0);
      expect(screen.getAllByText('0 ligne')).toHaveLength(2);
    });
  });

  // Owner decision Phase 3 Q5 (Bug-14004): the answer says when row security narrowed it.
  it.each([false, true])('shows the row-security badge beside the route (compact=%s)', (compact) => {
    renderBadges({ narrowed_by_row_security: true, route_reason: 'No matching stored result.' }, compact);
    expect(screen.getByTitle(/No matching stored result/)).toHaveTextContent('Source');
    expect(screen.getByText(narrowed)).toBeTruthy();
  });

  it.each([false, true])('labels a pending review rather than exposing the wire status (compact=%s)', (compact) => {
    renderBadges({}, compact, 'judge_pending');
    expect(screen.getByText(/Reviewing answer/)).toBeTruthy();
    expect(screen.queryByText(/judge_pending/)).toBeNull();
  });

  it.each([true, false])('identifies cached source rows without a citation (compact=%s)', (compact) => {
    renderBadges({ cache_status: 'cache_hit', route_reason: 'No active aggregate covers the requested grain and measures' }, compact);
    const badge = screen.getByTitle(/Served from the result cache.*No active aggregate/);
    expect(badge).toHaveTextContent('Result cache (original route: Source)');
    expect(badge.title).not.toMatch(/live/i);
  });

  it('describes same-model grand totals without inferring other models', () => {
    renderBadges({ route_reason: 'side-by-side governed grand totals' }, false, 'ok', 'composite');
    expect(screen.getByTitle('side-by-side governed grand totals')).toHaveTextContent('Combined queries');
  });

  it('shows no row-security badge when the answer was not narrowed', () => {
    renderBadges({ narrowed_by_row_security: false }, false);
    expect(screen.queryByText(narrowed)).toBeNull();
  });
});
