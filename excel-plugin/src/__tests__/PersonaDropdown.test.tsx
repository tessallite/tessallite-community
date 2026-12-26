import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import PersonaDropdown from '../components/PersonaSwitcher/PersonaDropdown';
import type { Persona } from '../types/tessallite';

const personas: Persona[] = [
  { id: 'p1', name: 'Executive', slug: 'exec', description: 'Exec view', included_measure_ids: ['m1'], included_dimension_ids: [], included_hierarchy_ids: [] },
  { id: 'p2', name: 'Analyst', slug: 'analyst', description: 'Analyst view', included_measure_ids: ['m1', 'm2'], included_dimension_ids: [], included_hierarchy_ids: [] },
  { id: 'p3', name: 'Marketing', slug: 'mktg', description: 'Marketing view', included_measure_ids: [], included_dimension_ids: ['d1'], included_hierarchy_ids: [] },
];

describe('PersonaDropdown', () => {
  it('renders "Persona:" label', () => {
    render(<PersonaDropdown personas={personas} activePersonaId={null} onSelect={vi.fn()} />);
    expect(screen.getByText('Persona:')).toBeDefined();
  });

  it('shows "Default" as initially selected', () => {
    render(<PersonaDropdown personas={personas} activePersonaId={null} onSelect={vi.fn()} />);
    expect(screen.getByText('Default')).toBeDefined();
  });

  it('returns null when personas array is empty', () => {
    const { container } = render(<PersonaDropdown personas={[]} activePersonaId={null} onSelect={vi.fn()} />);
    expect(container.innerHTML).toBe('');
  });
  it('pairs independent declared group IDs with persona and restores Automatic explicitly', () => {
    const onGroupSelect = vi.fn(), onSelect = vi.fn();
    render(<PersonaDropdown personas={personas} activePersonaId="p1" onSelect={onSelect}
      factGroups={[{id:'g1',model_id:'m1',name:'Same caption',slug:'one'},
        {id:'g2',model_id:'m1',name:'Same caption',slug:'two'}]}
      activeFactGroupId="g1" onGroupSelect={onGroupSelect} />);
    fireEvent.mouseDown(screen.getByRole('combobox', {name:'Fact group'}));
    fireEvent.click(screen.getAllByRole('option').find(option => option.dataset.value === 'g2')!);
    expect(onGroupSelect).toHaveBeenCalledWith('g2');
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByRole('combobox', {name:'Fact group'}));
    fireEvent.click(screen.getByRole('option', {name:'Automatic (current access)'}));
    expect(onGroupSelect).toHaveBeenLastCalledWith(null);
  });

  it.each([['loading', true, false], ['error', false, true]] as const)(
    '%s cannot replace a saved group with Automatic', (_, groupsLoading, groupsError) => {
      const onGroupSelect = vi.fn();
      render(<PersonaDropdown personas={personas} activePersonaId={null} onSelect={vi.fn()}
        activeFactGroupId="missing" onGroupSelect={onGroupSelect}
        groupsLoading={groupsLoading} groupsError={groupsError} />);
      expect(screen.queryByRole('combobox', {name:'Fact group'})).toBeNull();
      expect(onGroupSelect).not.toHaveBeenCalled();
    });

  it('shows the only fact group in its drop-down, with nothing to choose (Bug-19706)', () => {
    render(<PersonaDropdown personas={personas} activePersonaId={null} onSelect={vi.fn()} compact
      factGroups={[{id:'g1',model_id:'m1',name:'Payments',slug:'payments'}]}
      activeFactGroupId={null} onGroupSelect={vi.fn()} />);
    const list = screen.getByRole('combobox', {name:'Fact group'});
    expect(list.textContent).toBe('Payments');
    expect(list.getAttribute('aria-disabled')).toBe('true');
  });

  it('keeps an unavailable restored group disabled instead of choosing a same-caption replacement', () => {
    const onGroupSelect = vi.fn();
    render(<PersonaDropdown personas={[]} activePersonaId={null} onSelect={vi.fn()}
      factGroups={[{id:'other',model_id:'m1',name:'Same caption',slug:'other'}]}
      activeFactGroupId="missing" onGroupSelect={onGroupSelect} />);
    expect(screen.getByRole('combobox', {name:'Fact group'}).textContent).toContain('Selected context unavailable');
    fireEvent.mouseDown(screen.getByRole('combobox', {name:'Fact group'}));
    expect(screen.getByRole('option', {name:'Selected context unavailable'}).getAttribute('aria-disabled')).toBe('true');
    expect(onGroupSelect).not.toHaveBeenCalled();
  });
});
