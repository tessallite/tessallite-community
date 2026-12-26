import { act, fireEvent, renderHook, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { ConfirmProvider, useConfirm } from '../components/Confirm/ConfirmProvider';

it('settles simultaneous decisions in order and cancels unfinished work on close', async () => {
  const { result, unmount } = renderHook(useConfirm, { wrapper: ConfirmProvider });
  const decisions: Promise<boolean>[] = [];
  act(() => {
    for (const message of ['Overwrite cells?', 'Insert large result?', 'Replace table?']) {
      decisions.push(result.current(message));
    }
  });
  expect(screen.getByRole('dialog').textContent).toContain('Overwrite cells?');
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(screen.getByRole('dialog').textContent).toContain('Insert large result?');
  fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
  unmount();
  expect(await Promise.all(decisions)).toEqual([false, true, false]);
});
