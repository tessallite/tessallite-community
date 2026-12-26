/**
 * F-025-02 — CUBE Formula Wizard validation.
 *
 * The previous wizard POSTed the generated `=CUBEVALUE(...)` formula text to
 * /validate, which parses raw_query as SQL/DAX — an Excel formula is never SQL,
 * so validation ALWAYS failed and the Insert button stayed permanently
 * disabled. The fix validates the semantic intent client-side (the measure and
 * the chosen member are already resolved from the model API). These tests
 * assert that a valid selection reaches "Ready to insert" and enables Insert,
 * and that the wizard no longer calls the SQL validate endpoint at all.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import CubeFormulaWizard from '../components/CubeFunctions/CubeFormulaWizard';
import type { DiscoverMembersResponse, FieldCompatibilityResponse } from '../types/tessallite';

// Spy on the query-router client to prove validate is never called.
const validateSpy = vi.fn();
const discoverMembersSpy = vi.fn(async (..._args: Parameters<typeof import('../api/queryRouter').discoverMembers>): Promise<DiscoverMembersResponse> => ({
  members: [{ name: 'CREDIT', key: 'CREDIT' }, { name: 'LOAN', key: 'LOAN' }],
}));
const mockState = vi.hoisted(() => ({
  compatibility: undefined as FieldCompatibilityResponse | undefined,
}));
vi.mock('../api/queryRouter', () => ({
  discoverMembers: (...args: Parameters<typeof discoverMembersSpy>) => discoverMembersSpy(...args),
  validateQuery: (...args: unknown[]) => { validateSpy(...args); return Promise.resolve({ ok: true }); },
}));

vi.mock('../hooks/useModel', () => ({
  useFieldCompatibility: () => ({
    data: mockState.compatibility,
    isLoading: false,
    isError: false,
  }),
}));

const MEASURES = [
  { id: 'meas-1', name: 'base_amount', display_name: 'Base Amount', default_agg: 'sum' },
] as never[];
const DIMENSIONS = [
  { id: 'dim-1', name: 'account_type', display_name: 'Account Type' },
  { id: 'dim-2', name: 'product_category', display_name: 'Product Category' },
] as never[];

function renderWizard(onInsertFormula = vi.fn(), dimensions = DIMENSIONS) {
  render(
    <CubeFormulaWizard
      open
      onClose={vi.fn()}
      measures={MEASURES}
      dimensions={dimensions}
      projectId="p1"
      modelId="m1"
      connectionName="Tessallite"
      onInsertFormula={onInsertFormula}
    />,
  );
}

beforeEach(() => {
  validateSpy.mockClear();
  discoverMembersSpy.mockReset();
  discoverMembersSpy.mockResolvedValue({
    members: [{ name: 'CREDIT', key: 'CREDIT' }, { name: 'LOAN', key: 'LOAN' }],
  });
  mockState.compatibility = {
    model_id: 'm1',
    version_id: 'v1',
    generated_at: '2026-06-14T00:00:00Z',
    status: 'compatible',
    measures: {
      'meas-1': {
        name: 'Base Amount',
        compatible_dimension_ids: ['dim-1', 'dim-2'],
        incompatible_dimensions: {},
      },
    },
    multi_measure: null,
  };
});

describe('CubeFormulaWizard (F-025-02)', () => {
  it('enables Insert for a valid measure-only selection and never calls validate', async () => {
    renderWizard();

    // Step 1: pick a measure.
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    // Step 2: skip the optional filter.
    fireEvent.click(await screen.findByRole('button', { name: /next/i }));

    // Step 3: validation runs client-side -> Ready to insert, Insert enabled.
    await waitFor(() => {
      expect(screen.getByText(/Ready to insert/i)).toBeDefined();
    });
    const insertBtn = screen.getByRole('button', { name: /insert formula/i });
    expect(insertBtn.hasAttribute('disabled')).toBe(false);

    // The formula-text SQL validate endpoint must NOT be called.
    expect(validateSpy).not.toHaveBeenCalled();
  });

  it('inserts a CUBEVALUE formula using the TECHNICAL measure name, not the display name', async () => {
    const onInsert = vi.fn();
    renderWizard(onInsert);

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.click(await screen.findByRole('button', { name: /next/i }));
    await waitFor(() => screen.getByText(/Ready to insert/i));

    fireEvent.click(screen.getByRole('button', { name: /insert formula/i }));
    expect(onInsert).toHaveBeenCalledTimes(1);
    const [formula] = onInsert.mock.calls[0];
    expect(formula).toContain('CUBEVALUE');
    // M-1: the gateway resolves [Measures].[<technical name>] only. The emitted
    // formula must carry the technical name `base_amount`, never the display
    // name "Base Amount" (which the gateway returns empty -> #N/A on refresh).
    expect(formula).toContain('[Measures].[base_amount]');
    expect(formula).not.toContain('Base Amount');
  });

  it.each([{ truncated: true }, { truncated: false, complete: false }])(
    'allows paging and selection while warning of incomplete discovery %j', async flags => {
    discoverMembersSpy.mockResolvedValueOnce({
      members: [...Array.from({ length: 100 }, (_, i) => ({ name: String(i), key: String(i) })),
        { name: 'CREDIT', key: 'CREDIT' }],
      ...flags,
    });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    expect((await screen.findByRole('status')).textContent).toBe('Only part of the member list is shown.');
    fireEvent.click(screen.getByRole('button', { name: /more members/i }));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    expect(screen.getAllByRole('option')).toHaveLength(1);
    fireEvent.click(await screen.findByRole('option', { name: 'CREDIT' }));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    expect(await screen.findByText(/account_type.*CREDIT/)).toBeDefined();
  });

  it('emits the dimension+member reference with TECHNICAL dimension name and member key', async () => {
    const onInsert = vi.fn();
    renderWizard(onInsert);

    // Step 1: measure.
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    // Step 2: choose the dimension filter (the only combobox), then the member
    // (the second combobox that appears once the dimension's members load).
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Account Type'));
    // Member select renders after discoverMembers resolves -> 2 comboboxes.
    await waitFor(() => expect(screen.getAllByRole('combobox').length).toBe(2));
    const memberCombo = screen.getAllByRole('combobox')[1];
    fireEvent.mouseDown(memberCombo);
    fireEvent.click(await screen.findByRole('option', { name: 'CREDIT' }));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    await waitFor(() => screen.getByText(/Ready to insert/i));

    fireEvent.click(screen.getByRole('button', { name: /insert formula/i }));
    const [formula] = onInsert.mock.calls[0];
    // Technical dimension name `account_type` (NOT "Account Type") and the
    // member key, in the [Dim].[Dim].[Member] form the gateway accepts.
    expect(formula).toContain('[account_type].[account_type].[CREDIT]');
    expect(formula).not.toContain('Account Type');
  });

  it('filters optional dimension filters to dimensions compatible with the selected measure', async () => {
    mockState.compatibility = {
      model_id: 'm1',
      version_id: 'v1',
      generated_at: '2026-06-14T00:00:00Z',
      status: 'incompatible',
      measures: {
        'meas-1': {
          name: 'Base Amount',
          compatible_dimension_ids: ['dim-1'],
          incompatible_dimensions: {
            'dim-2': {
              code: 'NO_JOIN_PATH',
              message: 'Product Category cannot be used with Base Amount.',
              measure_id: 'meas-1',
              dimension_id: 'dim-2',
              compatible_dimension_ids: ['dim-1'],
              compatible_dimension_names: ['Account Type'],
            },
          },
        },
      },
      multi_measure: null,
    };
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    fireEvent.mouseDown(screen.getByRole('combobox'));
    expect(await screen.findByRole('option', { name: 'Account Type' })).toBeDefined();
    expect(screen.queryByRole('option', { name: 'Product Category' })).toBeNull();
  });

  it('R7-04: a late member response cannot overwrite the current dimension', async () => {
    let resolveAccountType!: (value: { members: { name: string; key: string }[] }) => void;
    discoverMembersSpy
      .mockImplementationOnce(() => new Promise(resolve => { resolveAccountType = resolve; }))
      .mockResolvedValueOnce({ members: [{ name: 'Hardware', key: 'HARDWARE' }] });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Product Category' }));

    await waitFor(() => expect(screen.getAllByRole('combobox')).toHaveLength(2));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    expect(await screen.findByRole('option', { name: 'Hardware' })).toBeDefined();
    resolveAccountType({ members: [{ name: 'CREDIT', key: 'CREDIT' }] });
    await waitFor(() => expect(screen.queryByRole('option', { name: 'CREDIT' })).toBeNull());
    expect(screen.getByRole('option', { name: 'Hardware' })).toBeDefined();
  });

  it('R7-04: a response arriving after Cancel cannot repopulate member state', async () => {
    let resolveMembers!: (value: { members: { name: string; key: string }[] }) => void;
    discoverMembersSpy.mockImplementationOnce(
      () => new Promise(resolve => { resolveMembers = resolve; }),
    );
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));
    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));

    resolveMembers({ members: [{ name: 'CREDIT', key: 'CREDIT' }] });
    await waitFor(() => expect(screen.queryByText('CREDIT')).toBeNull());
    expect(screen.queryByText(/No members found for this dimension/i)).toBeNull();
  });

  it('R7-04: distinguishes row-security denial from an empty dimension', async () => {
    discoverMembersSpy.mockResolvedValueOnce({
      members: [],
      security_rules_applied: ['__deny_all__'],
    });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    expect(await screen.findByText(/row-security permissions/i)).toBeDefined();
    expect(screen.queryByText(/No members found for this dimension/i)).toBeNull();
  });

  it('keeps allowed conformed members visible when a sibling group is denied', async () => {
    // The router preserves the allowed child's rule provenance, but does not
    // promote a denied sibling's sentinel to a whole-union denial.
    discoverMembersSpy.mockResolvedValueOnce({
      members: [{ name: 'NORTH', key: 'NORTH' }],
      security_rules_applied: ['allow-north'],
    });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    await waitFor(() => expect(screen.getAllByRole('combobox')).toHaveLength(2));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    expect(await screen.findByRole('option', { name: 'NORTH' })).toBeDefined();
    expect(screen.queryByText(/row-security permissions/i)).toBeNull();
  });

  it('keeps an allowed-empty conformed union distinct from total denial', async () => {
    discoverMembersSpy.mockResolvedValueOnce({
      members: [],
      security_rules_applied: ['allow-empty'],
    });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    expect(await screen.findByText(/No members found for this dimension/i)).toBeDefined();
    expect(screen.queryByText(/row-security permissions/i)).toBeNull();
  });

  it('R7-04: reports a successful empty dimension as empty, not failed', async () => {
    discoverMembersSpy.mockResolvedValueOnce({ members: [] });
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    expect(await screen.findByText(/No members found for this dimension/i)).toBeDefined();
    expect(screen.queryByText(/Members could not be loaded/i)).toBeNull();
    expect(screen.getByRole('button', { name: /next/i }).hasAttribute('disabled')).toBe(true);
  });

  it('R7-04: distinguishes a member-load failure from an empty dimension', async () => {
    discoverMembersSpy.mockRejectedValueOnce(new Error('network unavailable'));
    renderWizard();

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByRole('option', { name: 'Account Type' }));

    expect(await screen.findByText(/Members could not be loaded/i)).toBeDefined();
    expect(screen.queryByText(/No members found for this dimension/i)).toBeNull();
  });
});

describe('CUBE member discovery working group', () => {
  it('passes the selected group and discards a member response after the group changes', async () => {
    let complete!: (result: {members:{name:string;key:string}[]}) => void;
    discoverMembersSpy.mockImplementationOnce(() => new Promise(resolve=>{complete=resolve;}));
    const props = {open:true,onClose:vi.fn(),measures:MEASURES,dimensions:DIMENSIONS,
      projectId:'p1',modelId:'m1',personaId:'persona',connectionName:'scoped',onInsertFormula:vi.fn()};
    const {rerender} = render(<CubeFormulaWizard {...props} scope={{factGroupId:'g1'}} />);
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button',{name:/next/i}));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Account Type'));
    await waitFor(()=>expect(complete).toBeDefined());
    expect(discoverMembersSpy).toHaveBeenCalledWith('m1','account_type','persona',{factGroupId:'g1'});
    rerender(<CubeFormulaWizard {...props} scope={{factGroupId:'g2'}} />);
    complete({members:[{name:'OLD MEMBER',key:'OLD'}]});
    await waitFor(()=>expect(screen.queryByText('OLD MEMBER')).toBeNull());
    expect(props.onInsertFormula).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox').textContent).not.toContain('Base Amount');
  });
});

describe('CubeFormulaWizard typed member identity (T-DISC-02)', () => {
  it.each([
    [2026, '~TessalliteKey:v1:~i:MjAyNg'],
    [0, '~TessalliteKey:v1:~i:MA'],
    [true, '~TessalliteKey:v1:~b:dHJ1ZQ'],
    [false, '~TessalliteKey:v1:~b:ZmFsc2U'],
  ] as const)('previews and inserts the exact typed member %s', async (value, token) => {
    const onInsert = vi.fn();
    discoverMembersSpy.mockResolvedValueOnce({
      members: [{ name: String(value), key: String(value), value }],
    });
    renderWizard(onInsert);

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Account Type'));
    await waitFor(() => expect(screen.getAllByRole('combobox').length).toBe(2));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    fireEvent.click(await screen.findByRole('option', { name: String(value) }));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    const memberRef = `[account_type].[account_type].[${token}]`;
    const formula = `=CUBEVALUE("Tessallite","[Measures].[base_amount]","${memberRef}")`;
    await waitFor(() => expect(screen.getByText(formula)).toBeDefined());
    fireEvent.click(screen.getByRole('button', { name: /insert formula/i }));
    expect(onInsert).toHaveBeenCalledWith(formula, '');
  });
  it.each([
    ['{"name":"9007199254740993","value":9007199254740993,"member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~i:OTAwNzE5OTI1NDc0MDk5Mw]"}', '9007199254740993', '~TessalliteKey:v1:~i:OTAwNzE5OTI1NDc0MDk5Mw'],
    ['{"name":"1.0","value":1.0,"member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~f:MS4w]"}', '1.0', '~TessalliteKey:v1:~f:MS4w'],
    ['{"name":"0.0","value":0.0,"member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~f:MC4w]"}', '0.0', '~TessalliteKey:v1:~f:MC4w'],
  ])('uses owner identity through literal JSON parsing for preview and insert', async (wire, displayValue, token) => {
    const onInsert = vi.fn();
    discoverMembersSpy.mockResolvedValueOnce({ members: [JSON.parse(wire)] });
    renderWizard(onInsert);

    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Account Type'));
    await waitFor(() => expect(screen.getAllByRole('combobox').length).toBe(2));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    fireEvent.click(await screen.findByRole('option', { name: displayValue }));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    const memberRef = '[account_type].[account_type].[' + token + ']';
    const formula = '=CUBEVALUE("Tessallite","[Measures].[base_amount]","' + memberRef + '")';
    await waitFor(() => expect(screen.getByText(formula)).toBeDefined());
    fireEvent.click(screen.getByRole('button', { name: /insert formula/i }));
    expect(onInsert).toHaveBeenCalledWith(formula, '');
  });

  it.each([
    ['{"name":"true object","member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~j:eyJmbGFnIjp0cnVlfQ]"}', 'true object', '~TessalliteKey:v1:~j:eyJmbGFnIjp0cnVlfQ'],
    ['{"name":"true array","member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~j:W3RydWVd]"}', 'true array', '~TessalliteKey:v1:~j:W3RydWVd'],
    ['{"name":"exact decimal","member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~m:IjEyMzQ1Njc4OTAxMjM0NTY3ODkwLjEyMzQ1Njc4OTAxMjM0NTY3ODkwMSI]"}', 'exact decimal', '~TessalliteKey:v1:~m:IjEyMzQ1Njc4OTAxMjM0NTY3ODkwLjEyMzQ1Njc4OTAxMjM0NTY3ODkwMSI'],
    ['{"name":"native date","member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~d:IjIwMjYtMTAtMjMi]"}', 'native date', '~TessalliteKey:v1:~d:IjIwMjYtMTAtMjMi'],
    ['{"name":"native datetime","member_ref":"[account_type].[account_type].[~TessalliteKey:v1:~t:IjIwMjYtMTAtMjNUMTc6MTk6MDAuMTIzNDU2KzAxOjAwIg]"}', 'native datetime', '~TessalliteKey:v1:~t:IjIwMjYtMTAtMjNUMTc6MTk6MDAuMTIzNDU2KzAxOjAwIg'],
  ])('carries structured owner references unchanged into generated formulas', async (wire, displayValue, token) => {
    const onInsert = vi.fn();
    discoverMembersSpy.mockResolvedValueOnce({ members: [JSON.parse(wire)] });
    renderWizard(onInsert);
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Base Amount'));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.mouseDown(screen.getByRole('combobox'));
    fireEvent.click(await screen.findByText('Account Type'));
    await waitFor(() => expect(screen.getAllByRole('combobox').length).toBe(2));
    fireEvent.mouseDown(screen.getAllByRole('combobox')[1]);
    fireEvent.click(await screen.findByRole('option', { name: displayValue }));
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    const memberRef = '[account_type].[account_type].[' + token + ']';
    const formula = '=CUBEVALUE("Tessallite","[Measures].[base_amount]","' + memberRef + '")';
    await waitFor(() => expect(screen.getByText(formula)).toBeDefined());
    fireEvent.click(screen.getByRole('button', { name: /insert formula/i }));
    expect(onInsert).toHaveBeenCalledWith(formula, '');
  });

});
