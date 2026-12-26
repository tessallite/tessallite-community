import '@testing-library/jest-dom/vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import NamedSetCard from '../components/ReportBuilder/NamedSetCard';
import { ApiError } from '../api/client';
import { previewNamedSet } from '../api/modelService';
import { setActiveLocale } from '../i18n/runtime';
import { strings } from '../i18n/strings';
import type { NamedSet } from '../types/tessallite';

vi.mock('../api/modelService', () => ({ previewNamedSet: vi.fn() }));
afterEach(() => {
  setActiveLocale('en');
  vi.clearAllMocks();
});

const namedSet: NamedSet = {
  id: 'priority', name: 'priority', display_name: 'Priority customers',
  description: null, display_folder: null, scope: 0, expression: '', dimensions: null,
  builder_definition: null, list_type: 'fixed', certification_status: 'draft',
  replacement_id: null, owner_user_id: null, bind_dimension: null, updated_at: '2025-01-01',
};

it.each([
  { warnings: ['The query service is temporarily unavailable.'], items: [] },
  { warnings: ['Preview could not run the list\'s query: internal.table'], items: [{ ordinal: 1, caption: 'West', key: 'West' }] },
  { warnings: [], items: [] },
])('distinguishes server warnings from genuinely empty list previews', async ({ warnings, items }) => {
  vi.mocked(previewNamedSet).mockResolvedValue({
    items, warnings, total_count: items.length, truncated: false, explanation: null,
  });
  render(<NamedSetCard namedSet={namedSet} projectId="project" modelId="model"
    onAddToRows={vi.fn()} onAddToColumns={vi.fn()} onAddToFilter={vi.fn()} />);

  fireEvent.click(screen.getByRole('button', { name: /Preview members/i }));
  if (warnings.length > 0) {
    const notice = await screen.findByRole('status');
    expect(notice).toHaveTextContent(items.length ? /check the list definition/i : /try again later/i);
    expect(notice).not.toHaveTextContent('internal.table');
    expect(screen.queryByText(strings.namedSetLibrary.previewEmpty)).toBeNull();
  } else {
    expect(await screen.findByText(strings.namedSetLibrary.previewEmpty)).toBeVisible();
  }
  if (items.length > 0) expect(screen.getByText(/West/)).toBeVisible();
});

it('retries a warned preview when the user reopens it', async () => {
  vi.mocked(previewNamedSet)
    .mockResolvedValueOnce({
      items: [], warnings: ['The query service is temporarily unavailable.'],
      total_count: 0, truncated: false, explanation: null,
    })
    .mockResolvedValueOnce({
      items: [{ ordinal: 1, key: 'West', caption: 'West' }],
      total_count: 1, truncated: false, explanation: null,
    });
  setActiveLocale('fr');
  const addRows = vi.fn();
  render(<NamedSetCard namedSet={namedSet} projectId="project" modelId="model"
    onAddToRows={addRows} onAddToColumns={vi.fn()} onAddToFilter={vi.fn()} />);

  const preview = screen.getByRole('button', { name: /Aperçu des membres de Priority customers/i });
  fireEvent.click(preview);
  expect(await screen.findByRole('status')).toHaveTextContent('Réessayez plus tard');
  fireEvent.click(preview);
  fireEvent.click(preview);
  expect(await screen.findByText(/West/)).toBeVisible();
  expect(screen.queryByRole('status')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Insérer en lignes' }));
  expect(addRows).toHaveBeenCalledOnce();
});

it.each([
  [401, 'Session expirée'],
  [404, 'Liste introuvable'],
  [409, 'nouveau déploiement'],
  [429, 'Patientez'],
])('explains preview refusal %i without displaying service details', async (status, remedy) => {
  setActiveLocale('fr');
  vi.mocked(previewNamedSet).mockRejectedValueOnce(new ApiError(status, { detail: 'internal.table' }));
  render(<NamedSetCard namedSet={namedSet} projectId="project" modelId="model"
    onAddToRows={vi.fn()} onAddToColumns={vi.fn()} onAddToFilter={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: /Aperçu des membres de Priority customers/i }));
  const alert = await screen.findByRole('alert');
  expect(alert).toHaveTextContent(remedy);
  expect(alert).not.toHaveTextContent('internal.table');
});

it('offers the native published set even when a zone preview cannot resolve members', async () => {
  const insert = vi.fn();
  vi.mocked(previewNamedSet).mockResolvedValue({
    warnings: ['Requires one dimension'], items: [], total_count: 0, truncated: false, explanation: null,
  });
  render(<NamedSetCard namedSet={{ ...namedSet, list_type: 'advanced_mdx', expression: '[Priority]' }}
    projectId="project" modelId="model" onInsertAsFormulas={insert}
    onAddToRows={vi.fn()} onAddToColumns={vi.fn()} onAddToFilter={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: /Preview members/i }));
  await screen.findByRole('status');
  fireEvent.click(screen.getByRole('button', { name: /Insert as CUBESET/i }));
  expect(insert).toHaveBeenCalledWith(0, undefined);
});

it('requires a dimension for an unbound SQL list and uses its full count', async () => {
  const insert = vi.fn();
  vi.mocked(previewNamedSet).mockResolvedValue({
    items: [{ ordinal: 1, key: 'UK', caption: 'UK' }], total_count: 125, truncated: true, explanation: null,
  });
  render(<NamedSetCard namedSet={{ ...namedSet, list_type: 'sql_fixed' }}
    dimensions={[{ id: 'country', name: 'country', display_name: 'Country' }] as never[]}
    projectId="project" modelId="model" onInsertAsFormulas={insert}
    onAddToRows={vi.fn()} onAddToColumns={vi.fn()} onAddToFilter={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: /Preview members/i }));
  const button = await screen.findByRole('button', { name: /Insert as CUBESET/i });
  expect(button).toBeDisabled();
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'country' } });
  fireEvent.click(button);
  expect(insert).toHaveBeenCalledWith(125, 'country');
});
