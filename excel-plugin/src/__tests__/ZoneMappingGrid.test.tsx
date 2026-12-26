import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import ZoneMappingGrid, { type ZoneItem } from '../components/ReportBuilder/ZoneMappingGrid';
import { setActiveLocale } from '../i18n/runtime';
import { buildZoneFilters } from '../utils/zoneQuery';

// Numeric dimension (account id is a bigint) — gt/lt requires a number.
const FILTER_ITEM: ZoneItem = { id: 'dim-1', name: 'Account Id', zone: 'filters', operator: 'equals', values: [], data_type: 'bigint' };
// Date dimension — gt/lt requires a parseable date, NOT a number.
const DATE_FILTER_ITEM: ZoneItem = { id: 'dim-date', name: 'Business Date', zone: 'filters', operator: 'equals', values: [], data_type: 'date' };

function renderGrid(onUpdateFilter = vi.fn(), item: ZoneItem = FILTER_ITEM) {
  render(
    <ZoneMappingGrid
      items={[item]}
      onRemove={vi.fn()}
      onClear={vi.fn()}
      onInsertTable={vi.fn()}
      onOpenTemplates={vi.fn()}
      onUpdateFilter={onUpdateFilter}
    />,
  );
  return onUpdateFilter;
}

function renderGridWithCompatibilityBlock() {
  render(
    <ZoneMappingGrid
      items={[
        { id: 'measure-1', name: 'Revenue', zone: 'values' },
        { id: 'dim-product', name: 'Product', zone: 'rows' },
      ]}
      onRemove={vi.fn()}
      onClear={vi.fn()}
      onInsertTable={vi.fn()}
      onInsertChart={vi.fn()}
      onInsertLocalPivot={vi.fn()}
      onOpenTemplates={vi.fn()}
      compatibilityWarning={{
        title: 'Selected fields are not compatible',
        messages: ['Product with Revenue: Product has no join path to Revenue.'],
        compatibleDimensionNames: ['School'],
      }}
      insertDisabledReason="Remove incompatible fields before inserting this report."
    />,
  );
}

function openFilterDialog(name: RegExp = /Account Id/i) {
  // The filter chip is clickable; clicking opens the edit dialog.
  fireEvent.click(screen.getByText(name));
}

function setOperator(label: RegExp) {
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Operator' }));
  const listbox = screen.getByRole('listbox');
  fireEvent.click(within(listbox).getByText(label));
}

function valueField(): HTMLElement {
  // The values TextField label switches between "Value (number)" and
  // "Values (comma-separated)" depending on the operator.
  return screen.getByRole('textbox');
}

describe('ZoneMappingGrid filter validation', () => {
  it.each([
    ['Is null', 'is_null', []], ['Is not null', 'is_not_null', []], ['Is empty text', 'equals', ['']],
    ['At least', 'gte', ['0']], ['At most', 'lte', ['0']],
  ] as const)('applies %s with its own operands', (label, operator, operands) => {
    const update = renderGrid();
    openFilterDialog();
    setOperator(new RegExp('^' + label + '$'));
    if (operands[0] === '0') fireEvent.change(valueField(), { target: { value: '0' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));
    expect(update).toHaveBeenCalledWith('dim-1', operator, operands);
  });

  it('rejects a non-numeric value for Greater Than and does not apply', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Greater Than$/);
    fireEvent.change(valueField(), { target: { value: 'abc' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(screen.getByText(/is not a number/i)).toBeDefined();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('rejects a Greater Than input containing two numbers', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Greater Than$/);
    fireEvent.change(valueField(), { target: { value: '100, 200' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(screen.getByText(/is not a number/i)).toBeDefined();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it.each([
    { label: /^Equals$/, operator: 'equals', input: 'Acme, Inc.', values: ['Acme, Inc.'] },
    { label: /^In Set$/, operator: 'set', input: '"Acme, Inc.", "Beta ""Holdings"""', values: ['Acme, Inc.', 'Beta "Holdings"'] },
  ])('sends complete values for $operator', ({ label, operator, input, values }) => {
    const item: ZoneItem = { id: 'customer', name: 'Customer', zone: 'filters' };
    const calls: ReturnType<typeof buildZoneFilters>[] = [];
    renderGrid(vi.fn((id: string, op: string, operands: string[]) => {
      calls.push(buildZoneFilters([{ ...item, id, operator: op, values: operands }], {}));
    }), item);
    openFilterDialog(/Customer/i);
    setOperator(label);
    fireEvent.change(valueField(), { target: { value: input } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(calls).toEqual([[{ dimension: 'customer', operator, values }]]);
  });

  it('keeps a stored set intact when it is reopened and applied', () => {
    const item: ZoneItem = { id: 'customer', name: 'Customer', zone: 'filters', operator: 'set', values: ['Acme, Inc.', 'Beta "Holdings"'] };
    const onUpdate = renderGrid(vi.fn(), item);
    openFilterDialog(/Customer/i);
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenCalledWith('customer', 'set', item.values);
  });

  it.each([
    { from: 'equals', to: /^In Set$/, operator: 'set', member: 'Acme, Inc.' },
    { from: 'set', to: /^Equals$/, operator: 'equals', member: 'Acme, Inc.' },
    { from: 'set', to: /^Equals$/, operator: 'equals', member: ' Acme "Global", Inc. ' },
    { from: 'set', to: /^Equals$/, operator: 'equals', member: '' },
  ])('preserves "$member" when changing $from to $operator', ({ from, to, operator, member }) => {
    const onUpdate = renderGrid(vi.fn(), { ...FILTER_ITEM, operator: from, values: [member] });
    openFilterDialog();
    setOperator(to);
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenCalledExactlyOnceWith('dim-1', operator, [member]);
  });

  it('requires choosing a member before applying a set as an equality filter', () => {
    const onUpdate = renderGrid(vi.fn(), { ...FILTER_ITEM, operator: 'set', values: ['Beta', 'Acme, Inc.'] });
    openFilterDialog();
    setOperator(/^Equals$/);

    const apply = screen.getByRole('button', { name: /apply/i });
    expect(apply).toBeDisabled();
    fireEvent.click(apply);
    expect(onUpdate).not.toHaveBeenCalled();

    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Choose one filter value' }));
    fireEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: '"Acme, Inc."' }));
    fireEvent.click(apply);
    expect(onUpdate).toHaveBeenCalledExactlyOnceWith('dim-1', 'equals', ['Acme, Inc.']);
  });

  it('rejects an unclosed quote in a set', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^In Set$/);
    fireEvent.change(valueField(), { target: { value: '"Acme, Inc.' } });
    setOperator(/^Equals$/);
    expect(screen.getByRole('combobox', { name: 'Operator' })).toHaveTextContent('In Set');
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(screen.getByText(/close quoted values/i)).toBeDefined();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('applies a valid numeric Greater Than value', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Greater Than$/);
    fireEvent.change(valueField(), { target: { value: '100' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenCalledWith('dim-1', 'gt', ['100']);
  });

  it('auto-swaps a reversed Date Range and notes the reorder', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Date Range$/);
    fireEvent.change(valueField(), { target: { value: '2025-12-31, 2025-01-01' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenCalledWith('dim-1', 'inDateRange', ['2025-01-01', '2025-12-31']);
    expect(screen.getByText(/reordered/i)).toBeDefined();
  });

  it('leaves an in-order Date Range untouched and closes', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Date Range$/);
    fireEvent.change(valueField(), { target: { value: '2025-01-01, 2025-12-31' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenCalledWith('dim-1', 'inDateRange', ['2025-01-01', '2025-12-31']);
    expect(screen.queryByText(/reordered/i)).toBeNull();
  });

  // Bug-1062: a Greater Than on a DATE dimension is server-valid SQL
  // (business_date > '2025-06-01' → 159,683,175.08 live). The round-2 numeric
  // gate wrongly rejected it as "not a number"; the type-aware gate must apply it.
  it('applies a Greater Than date on a date dimension (no numeric rejection)', () => {
    const onUpdate = renderGrid(vi.fn(), DATE_FILTER_ITEM);
    openFilterDialog(/Business Date/i);
    setOperator(/^Greater Than$/);
    fireEvent.change(valueField(), { target: { value: '2025-06-01' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(screen.queryByText(/is not a number/i)).toBeNull();
    expect(onUpdate).toHaveBeenCalledWith('dim-date', 'gt', ['2025-06-01']);
  });

  it('rejects a non-date value for Greater Than on a date dimension', () => {
    const onUpdate = renderGrid(vi.fn(), DATE_FILTER_ITEM);
    openFilterDialog(/Business Date/i);
    setOperator(/^Greater Than$/);
    fireEvent.change(valueField(), { target: { value: 'not-a-date' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(screen.getByText(/is not a date/i)).toBeDefined();
    expect(onUpdate).not.toHaveBeenCalled();
  });

  it('reverts the applied filter when Cancel is clicked after a notice', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Date Range$/);
    fireEvent.change(valueField(), { target: { value: '2025-12-31, 2025-01-01' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenNthCalledWith(1, 'dim-1', 'inDateRange', ['2025-01-01', '2025-12-31']);

    // Cancel after the notice reverts to the pre-edit equals/[] state.
    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));
    expect(onUpdate).toHaveBeenNthCalledWith(2, 'dim-1', 'equals', []);
  });

  it('keeps the applied filter when Done is clicked after a notice', () => {
    const onUpdate = renderGrid();
    openFilterDialog();
    setOperator(/^Date Range$/);
    fireEvent.change(valueField(), { target: { value: '2025-12-31, 2025-01-01' } });
    fireEvent.click(screen.getByRole('button', { name: /apply/i }));

    expect(onUpdate).toHaveBeenNthCalledWith(1, 'dim-1', 'inDateRange', ['2025-01-01', '2025-12-31']);
    // Done closes without a second (reverting) call.
    fireEvent.click(screen.getByRole('button', { name: /done/i }));
    expect(onUpdate).toHaveBeenCalledTimes(1);
  });

  it('shows compatibility guidance and disables insert actions while incompatible fields remain', () => {
    renderGridWithCompatibilityBlock();

    expect(screen.getByText('Selected fields are not compatible')).toBeDefined();
    expect(screen.getByText(/Product has no join path to Revenue/)).toBeDefined();
    expect(screen.getByText(/Compatible dimensions: School/)).toBeDefined();
    expect(screen.getByRole('button', { name: /table/i }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: /chart/i }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: /pivot/i }).hasAttribute('disabled')).toBe(true);
  });
});

describe('filter chip operator label (Bug-13216)', () => {
  it('shows the translated operator, not its key', () => {
    renderGrid(vi.fn(), { ...FILTER_ITEM, operator: 'notEquals', values: ['Cairo'] });
    expect(screen.getByText('Account Id Not Equals Cairo')).toBeTruthy();
    expect(screen.queryByText(/notEquals/)).toBeNull();
  });

  it.each([
    ['gt', 'Supérieur à'], ['lt', 'Inférieur à'],
    ['set', 'Dans la liste'], ['inDateRange', 'Plage de dates'],
  ])('uses the localized editor label for %s', (operator, label) => {
    setActiveLocale('fr');
    try {
      renderGrid(vi.fn(), { ...FILTER_ITEM, operator, values: ['100'] });
      expect(screen.getByText('Account Id ' + label + ' 100')).toBeVisible();
    } finally {
      setActiveLocale('en');
    }
  });

  it('distinguishes a comma in one member from the separator between members', () => {
    renderGrid(vi.fn(), { ...FILTER_ITEM, operator: 'set', values: ['Acme, Inc.'] });
    renderGrid(vi.fn(), { ...FILTER_ITEM, operator: 'set', values: ['Acme', 'Inc.'] });

    expect(screen.getByText(/"Acme, Inc\."$/)).toBeVisible();
    expect(screen.getByText(/ Acme, Inc\.$/)).toBeVisible();
  });
});
