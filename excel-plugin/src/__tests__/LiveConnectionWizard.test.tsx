/**
 * Bug-6707 / Bug-6727 — the LiveConnectionWizard's connect step must:
 * 1. Instruct the user to set the connection's Friendly Name to exactly
 *    TESSALLITE_CONNECTION_NAME ("Tessallite") — every CUBE formula this
 *    add-in inserts hard-requires it (F-025-10).
 * 2. (Bug-6727) Use the Server-name flow ("From Database > From Analysis
 *    Services"), show the derived XMLA endpoint URL, and demote the raw
 *    MSOLAP connection string to an advanced expandable section.
 */
import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import LiveConnectionWizard from '../components/Connection/LiveConnectionWizard';
import { TESSALLITE_CONNECTION_NAME } from '../utils/excelFormulas';
import { readNativeConnection, recordNativeConnection } from '../utils/nativeConnection';
import { installExcelShim } from '../../tests-harness/lib/excelShim';
import { strings } from '../i18n/strings';

beforeEach(() => {
  vi.stubEnv('VITE_GATEWAY_XMLA_PUBLIC_URL', undefined);
  vi.stubEnv('VITE_GATEWAY_URL', undefined);
});
afterEach(() => vi.unstubAllEnvs());

async function openConnectStep() {
  render(
    <LiveConnectionWizard
      open
      onClose={vi.fn()}
      serverUrl="https://gateway.example.com"
      catalog="modelx"
    />,
  );
  // Step 0 requires an XMLA username before "Next" enables.
  fireEvent.change(screen.getByLabelText(/XMLA Username/i), {
    target: { value: 'analyst@example.com' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Next' }));
  await screen.findByText(strings.liveConnection.serverFlowTitle);
}

async function openVerifyStep() {
  await openConnectStep();
  fireEvent.click(screen.getByRole('button', { name: 'Next' }));
}

describe('LiveConnectionWizard connection-name instruction (Bug-6707)', () => {
  it('tells the user on the connect step to name the connection exactly TESSALLITE_CONNECTION_NAME', async () => {
    await openConnectStep();

    const instruction = screen.getByText(
      (content) => content.includes(`"${TESSALLITE_CONNECTION_NAME}"`) && /friendly name/i.test(content),
    );
    expect(instruction).toBeDefined();
    // The remedy for an already-created connection must also be present.
    expect(instruction.textContent).toMatch(/rename/i);
  });
});

describe('LiveConnectionWizard server-name flow (Bug-6727)', () => {
  it.each([
    [' https://xmla.example.test:8443/ ', 'https://general.example.test',
      'https://xmla.example.test:8443/api/v1/xmla/'],
    ['', 'https://general.example.test', 'https://general.example.test/api/v1/xmla/'],
    [undefined, undefined, 'https://gateway.example.com/api/v1/xmla/'],
  ] as const)('shows the same endpoint for XMLA base %s and gateway %s', async (base, gateway, endpoint) => {
    vi.stubEnv('VITE_GATEWAY_XMLA_PUBLIC_URL', base);
    vi.stubEnv('VITE_GATEWAY_URL', gateway);
    await openConnectStep();
    expect(screen.getByText(endpoint)).toBeDefined();
    fireEvent.click(screen.getByText(/Advanced: raw connection string/i));
    expect(screen.getByText(content => content.includes('Data Source=' + endpoint + ';'))).toBeDefined();
  });

  it('instructs the From Database > From Analysis Services menu path', async () => {
    await openConnectStep();

    expect(
      screen.getByText('Data > Get Data > From Database > From Analysis Services'),
    ).toBeDefined();
  });

  it('instructs checking Only Create Connection', async () => {
    await openConnectStep();

    expect(screen.getByText('"Only Create Connection"')).toBeDefined();
  });

  it('demotes the raw MSOLAP connection string to an advanced section', async () => {
    await openConnectStep();

    // The raw connection string should NOT be immediately visible.
    const advancedToggle = screen.getByText(/Advanced: raw connection string/i);
    expect(advancedToggle).toBeDefined();

    // Click to expand the advanced section.
    fireEvent.click(advancedToggle);

    // Now the MSOLAP string should be visible.
    expect(
      screen.getByText((content) => content.includes('Provider=MSOLAP')),
    ).toBeDefined();
  });
});

describe('LiveConnectionWizard verification boundary (R7-05)', () => {
  it('does not claim the native workbook connection was created or verified', async () => {
    await openVerifyStep();

    expect(screen.getByText('Setup instructions completed — connection not verified')).toBeDefined();
    expect(screen.queryByText('Connection created')).toBeNull();
    expect(screen.getByText(/cannot inspect Excel's native workbook connections/i)).toBeDefined();
    expect(screen.getByText(/changing them does not rebind an existing workbook connection/i)).toBeDefined();
  });

  it('requires the intended connection, catalog, known-value result, and refresh check', async () => {
    await openVerifyStep();

    expect(screen.getByText(/connection name is exactly "Tessallite".*catalog "modelx"/i)).toBeDefined();
    expect(screen.getByText(/CUBE Formula Wizard.*CUBEVALUE.*measure whose total you already know/i)).toBeDefined();
    expect(screen.getByText(/expected number, not #NAME\?, #N\/A, or a different total/i)).toBeDefined();
    expect(screen.getByText(/Data > Refresh All.*same expected number/i)).toBeDefined();
  });
});

describe('scope-specific native connection instructions', () => {
  it('carries the declared scope in the server address and keeps the one connection name the formulas use', async () => {
    render(<LiveConnectionWizard open onClose={vi.fn()} serverUrl="https://gateway.example.com"
      catalog="modelx" scope={{modelId:'model',personaId:'persona',factGroupId:'group'}} />);
    fireEvent.change(screen.getByLabelText(/XMLA Username/i),{target:{value:'user@example.com'}});
    fireEvent.click(screen.getByRole('button',{name:'Next'}));
    const endpoint='https://gateway.example.com/api/v1/xmla/?model_id=model&persona_id=persona&fact_group_id=group';
    expect(await screen.findByText(endpoint)).toBeDefined();
    expect(screen.getByText(text=>text.includes(`"${TESSALLITE_CONNECTION_NAME}"`) && /friendly name/i.test(text))).toBeDefined();
    fireEvent.click(screen.getByText(/Advanced: raw connection string/i));
    expect(screen.getByText(text=>text.includes('Data Source='+endpoint))).toBeDefined();
    fireEvent.click(screen.getByRole('button',{name:'Next'}));
    expect(screen.getByText(text=>text.includes(`server address "${endpoint}" and catalog "modelx"`))).toBeDefined();
    expect(screen.getByText(/connection not verified/i)).toBeDefined();
  });

  it('withdraws the confirmed connection before a change, so an abandoned or unsaved change confirms nothing after reopening', async () => {
    const excel = installExcelShim();
    // A new add-in activation reads only what the document saved.
    const reopen = async () => {
      excel.workbook.reloadSettings();
      vi.resetModules();
      return import('../utils/nativeConnection');
    };
    try {
      const modelA = { endpoint: 'https://gateway.example.com/api/v1/xmla/?model_id=other', catalog: 'acme__sales__other' };
      const modelB = {
        endpoint: 'https://gateway.example.com/api/v1/xmla/?model_id=model&persona_id=persona&fact_group_id=group',
        catalog: 'modelx',
      };
      expect(await recordNativeConnection(modelA)).toBe(true);
      render(<LiveConnectionWizard open onClose={vi.fn()} serverUrl="https://gateway.example.com"
        catalog="modelx" scope={{modelId:'model',personaId:'persona',factGroupId:'group'}} />);
      expect(screen.getByRole('alert').textContent).toContain(`server address "${modelA.endpoint}"`);
      const next = () => fireEvent.click(screen.getByRole('button',{name:'Next'}));
      fireEvent.change(screen.getByLabelText(/XMLA Username/i),{target:{value:'user@example.com'}});

      // The user starts changing the connection to model B, then abandons it.
      next();
      expect(await screen.findByText(modelB.endpoint)).toBeDefined();
      expect(readNativeConnection()).toBeNull();
      fireEvent.click(screen.getByRole('button',{name:strings.liveConnection.close}));
      let fresh = await reopen();
      expect(fresh.checkNativeConnection(fresh.readNativeConnection(), modelA).kind).toBe('not_recorded');

      // Confirmed for A again; this time the change to B is confirmed but the
      // workbook cannot save the confirmation.
      expect(await recordNativeConnection(modelA)).toBe(true);
      fireEvent.change(screen.getByLabelText(/XMLA Username/i),{target:{value:'user@example.com'}});
      next();
      await screen.findByText(modelB.endpoint);
      next();
      const confirm = () => screen.getByRole('button',{name:strings.liveConnection.confirmSetup}) as HTMLButtonElement;
      excel.workbook.settingsSaveStatuses.push('failed');
      fireEvent.click(confirm());
      expect(await screen.findByText(strings.liveConnection.recordFailed)).toBeDefined();
      expect(screen.queryByText(strings.liveConnection.connectionRecorded)).toBeNull();
      expect(readNativeConnection()).toBeNull();
      fresh = await reopen();
      expect(fresh.checkNativeConnection(fresh.readNativeConnection(), modelA).kind).toBe('not_recorded');
      expect(fresh.checkNativeConnection(fresh.readNativeConnection(), modelB).kind).toBe('not_recorded');

      // The retry is saved: B is the workbook's connection, A is refused.
      expect(confirm().disabled).toBe(false);
      fireEvent.click(confirm());
      expect(await screen.findByText(strings.liveConnection.connectionRecorded)).toBeDefined();
      expect(screen.queryByText(strings.liveConnection.recordFailed)).toBeNull();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(confirm().disabled).toBe(true);
      fresh = await reopen();
      expect(fresh.checkNativeConnection(fresh.readNativeConnection(), modelB).kind).toBe('matches');
      expect(fresh.checkNativeConnection(fresh.readNativeConnection(), modelA).kind).toBe('other_scope');
    } finally {
      excel.restore();
    }
  });

  it('refuses to start a change when the workbook cannot save the withdrawal', async () => {
    const excel = installExcelShim();
    try {
      excel.workbook.settingsSaveStatuses.push('failed');
      render(<LiveConnectionWizard open onClose={vi.fn()} serverUrl="https://gateway.example.com" catalog="modelx" />);
      fireEvent.change(screen.getByLabelText(/XMLA Username/i), { target: { value: 'analyst@example.com' } });
      fireEvent.click(screen.getByRole('button', { name: 'Next' }));
      expect((await screen.findByRole('alert')).textContent).toBe(strings.liveConnection.withdrawFailed);
      expect(screen.queryByText('https://gateway.example.com/api/v1/xmla/')).toBeNull();
    } finally {
      excel.restore();
    }
  });
});


describe('qualified catalogue availability (Bug-11788)', () => {
  it('waits for the selected catalogue before showing connection instructions', async () => {
    const props = {open: true, onClose: vi.fn(), serverUrl: 'https://gateway.example.com'};
    const {rerender} = render(<LiveConnectionWizard {...props} catalog="" />);
    fireEvent.change(screen.getByLabelText(/XMLA Username/i), {
      target: {value: 'analyst@example.com'},
    });
    expect((screen.getByRole('button', {name: 'Next'}) as HTMLButtonElement).disabled).toBe(true);
    rerender(<LiveConnectionWizard {...props} catalog="acme__sales__orders__analyst" />);
    fireEvent.click(screen.getByRole('button', {name: 'Next'}));
    fireEvent.click(await screen.findByText(/Advanced: raw connection string/i));
    expect(screen.getByText(text => text.includes('Initial Catalog=acme__sales__orders__analyst'))).toBeDefined();
  });
});
