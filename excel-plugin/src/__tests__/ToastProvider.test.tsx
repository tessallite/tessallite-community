import { useState } from 'react';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  MAX_ACTIVE_TOASTS,
  ToastProvider,
  ToastViewport,
  useToast,
} from '../components/Toast/ToastProvider';
import { templates } from '../i18n/strings';

function Harness() {
  const { showToast, resolveToast } = useToast();
  const [actionCount, setActionCount] = useState(0);
  return (
    <>
      <button onClick={() => showToast('first outage', 'error', { key: 'health' })}>first</button>
      <button onClick={() => showToast('updated outage', 'error', { key: 'health' })}>update</button>
      <button onClick={() => resolveToast('health')}>resolve</button>
      {[1, 2, 3, 4].map(number => (
        <button key={number} onClick={() => showToast(`error ${number}`, 'error')}>{`error-${number}`}</button>
      ))}
      <button onClick={() => showToast('warning 1', 'warning')}>warning-1</button>
      <button onClick={() => showToast('retryable', 'error', {
        key: 'chat',
        actionLabel: 'Retry',
        onAction: () => setActionCount(count => count + 1),
      })}>action</button>
      <span data-testid="action-count">{actionCount}</span>
    </>
  );
}

function renderHarness() {
  render(
    <ToastProvider>
      <Harness />
      <ToastViewport />
    </ToastProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('ToastProvider incident lifecycle (R7-06)', () => {
  it('renders concurrent messages in one bounded in-flow region', () => {
    renderHarness();
    fireEvent.click(screen.getByText('error-1'));
    fireEvent.click(screen.getByText('warning-1'));

    const viewport = screen.getByTestId('toast-viewport');
    expect(viewport.dataset.layout).toBe('in-flow');
    expect(viewport.contains(screen.getByText('error 1'))).toBe(true);
    expect(viewport.contains(screen.getByText('warning 1'))).toBe(true);
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(screen.getAllByRole('status')).toHaveLength(1);
    expect(getComputedStyle(viewport).position).not.toBe('fixed');
    expect(getComputedStyle(viewport).overflowY).toBe('auto');
    fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Close' }));
    expect(screen.queryByText('error 1')).toBeNull();
    expect(screen.getByText('warning 1')).toBeDefined();
  });

  it('replaces and resolves a stable incident instead of accumulating errors', () => {
    renderHarness();
    fireEvent.click(screen.getByText('first'));
    fireEvent.click(screen.getByText('update'));

    expect(screen.queryByText('first outage')).toBeNull();
    expect(screen.getByText('updated outage')).toBeDefined();
    expect(screen.getAllByRole('alert')).toHaveLength(1);

    fireEvent.click(screen.getByText('resolve'));
    expect(screen.queryByText('updated outage')).toBeNull();
  });

  it('bounds the active notification stack', () => {
    renderHarness();
    [1, 2, 3, 4].forEach(number => fireEvent.click(screen.getByText(`error-${number}`)));

    expect(screen.getAllByRole('alert')).toHaveLength(MAX_ACTIVE_TOASTS);
    expect(screen.queryByText('error 1')).toBeNull();
    expect(screen.getByText('error 4')).toBeDefined();
  });

  it('runs a host action once and removes its notification', () => {
    renderHarness();
    fireEvent.click(screen.getByText('action'));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(screen.getByTestId('action-count').textContent).toBe('1');
    expect(screen.queryByText('retryable')).toBeNull();
  });

  it('does not let an older auto-dismiss timer remove a keyed replacement', () => {
    vi.useFakeTimers();
    function TimedHarness() {
      const { showToast } = useToast();
      return (
        <>
          <button onClick={() => showToast('starting', 'info', { key: 'operation' })}>starting</button>
          <button onClick={() => showToast('failed', 'error', { key: 'operation' })}>failed</button>
        </>
      );
    }
    render(<ToastProvider><TimedHarness /><ToastViewport /></ToastProvider>);
    fireEvent.click(screen.getByText('starting'));
    fireEvent.click(screen.getByText('failed'));

    act(() => vi.advanceTimersByTime(5000));
    expect(screen.getByRole('alert').textContent).toContain('failed');
  });
});

/**
 * Bug-10100: a long refusal rendered scrambled over the pane text.
 *
 * The overlap itself was the fixed-position overlay the viewport used before
 * Bug-10181 made the region in-flow (covered by the first test above). What was
 * still missing is a guarantee that the TEXT of a long message stays inside the
 * narrow pane: an unbreakable token (a measure name with no spaces) overflows
 * a ~320px pane sideways unless the message box is allowed to break it.
 *
 * Test escape: no test rendered a long message or asserted its wrapping.
 * Guard: this block. Tier: T1.
 */
describe('Bug-10100: a long notification stays inside the task pane', () => {
  function LongMessageHarness() {
    const { showToast } = useToast();
    return (
      <button
        onClick={() => showToast(
          templates.toasts.localPivotUnsafeMeasures(['Avg Transaction']),
          'warning',
        )}
      >
        long
      </button>
    );
  }

  it('renders the whole refusal and wraps it instead of overflowing', () => {
    render(<ToastProvider><LongMessageHarness /><ToastViewport /></ToastProvider>);
    fireEvent.click(screen.getByText('long'));

    const message = screen.getByTestId('toast-message');
    // The reason must be readable in full -- truncating it is what made the
    // original report unreadable.
    expect(message.textContent).toBe(
      templates.toasts.localPivotUnsafeMeasures(['Avg Transaction']),
    );
    const style = getComputedStyle(message);
    // Shrinkable flex item: without min-width:0 the text box keeps its content
    // width and pushes the close control out of the pane.
    expect(style.minWidth).toBe('0px');
    // A single long token must break rather than overflow sideways.
    expect(style.overflowWrap).toBe('anywhere');
    // The message must not be laid out on one unbroken line.
    expect(style.whiteSpace === 'nowrap' || style.whiteSpace === 'pre').toBe(false);
    // And it still sits in the in-flow region, not an overlay above the pane.
    const viewport = screen.getByTestId('toast-viewport');
    expect(viewport.contains(message)).toBe(true);
    expect(getComputedStyle(viewport).position).not.toBe('fixed');
  });
});
