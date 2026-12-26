/** Drives the deployed pane and returns exactly what the worksheet received. */
import { chromium, expect, type Page } from '@playwright/test';

import { navigateAuthenticated, type BrowserLoginProfile } from '../../../frontend/e2e-live/browserNavigation';
import { runJsonInput } from './harnessEnv.mjs';
import { prettifyName } from '../../../shared-ui/src/utils/chartSpec';

import { addToZone, insert, openPane, waitForLibraries, workbookUntil, type PaneSession } from './pane';

type Layout = {
  measure: string;
  rows: string[];
  columns: string[];
  filters: [dimension: string, value: string][];
};

type Matrix = {
  executable?: string;
  verifyTls: boolean;
  session: PaneSession;
  shimPath: string;
  queries?: Layout[];
  agent?: {
    conversation: { id: string; title: string };
    question?: string;
    turn?: { column: string; legacyKpi: boolean };
    browserProfile?: BrowserLoginProfile;
  };
};

async function applyFilter(page: Page, dimension: string, value: string) {
  await addToZone(page, dimension, 'Filter');
  await page.getByRole('button', { name: dimension, exact: true }).click();
  const dialog = page.getByRole('dialog');
  // The Report Builder's list grammar represents an empty text member as "".
  if (value === '') {
    await dialog.getByRole('combobox', { name: 'Operator' }).click();
    await page.getByRole('option', { name: 'In Set', exact: true }).click();
  }
  await dialog.getByRole('textbox').fill(value === '' ? '""' : value);
  await dialog.getByRole('button', { name: 'Apply', exact: true }).click();
  await dialog.waitFor({ state: 'hidden' });
}

async function readKpi(page: Page, column: string, legacyKpi?: boolean) {
  const log = page.getByRole('log');
  const value = legacyKpi
    ? log.frameLocator('iframe[title="Rendered answer output"]').locator('span').first()
    : log.getByText(prettifyName(column), { exact: true })
      .and(log.locator('.MuiTypography-caption')).locator('xpath=following-sibling::*[1]');
  await expect(value).toBeVisible({ timeout: 60_000 });
  return (await value.innerText()).trim();
}

async function inspectAgent(page: Page, config: Matrix, agent: NonNullable<Matrix['agent']>) {
  await page.getByRole('tab', { name: 'Ask', exact: true }).click();
  await page.getByRole('button', { name: 'Conversation history' }).click();
  await page.getByRole('menuitem').filter({ hasText: agent.conversation.title }).click();
  if (agent.question) {
    await page.getByRole('textbox', { name: 'Message input', exact: true }).fill(agent.question);
    await page.getByRole('button', { name: 'Send message', exact: true }).click();
    await page.getByRole('log').getByRole('button', { name: 'Insert Table', exact: true }).click({ timeout: 180_000 });
    const result = await workbookUntil(page, snapshot =>
      snapshot.sheets.some(sheet => sheet.tables.length > 0), 'record the agent table');
    return result.sheets.flatMap(sheet => sheet.tables)[0];
  }
  if (!agent.turn) throw new Error('A scalar display check requires the governed result column');
  const { column, legacyKpi } = agent.turn;
  const excel = await readKpi(page, column, legacyKpi);
  const web = await page.context().newPage();
  const profile = agent.browserProfile;
  if (!profile) throw new Error('The rendered web card requires a browser profile');
  const url = new URL(
    `/tenants/${profile.tenantSlug}/projects/${config.session.project}/agent`,
    profile.frontendUrl,
  );
  url.searchParams.set('conversation', agent.conversation.id);
  await navigateAuthenticated(web, profile, url.href);
  const browser = await readKpi(web, column, legacyKpi);
  return { excel, browser };
}

async function recordTable(page: Page, query: Layout, model: string) {
  await waitForLibraries(page);
  await addToZone(page, query.measure, 'Values');
  // Configure the filter before adding the same dimension as a grouping chip.
  for (const [field, value] of query.filters) await applyFilter(page, field, value);
  for (const field of query.rows) await addToZone(page, field, 'Rows');
  for (const field of query.columns) await addToZone(page, field, 'Columns');

  const [response] = await Promise.all([
    page.waitForResponse(response => {
      const request = response.request();
      return request.method() === 'POST'
        && new URL(response.url()).pathname.endsWith('/api/v1/plugin/execute')
        && request.postDataJSON().model_id === model;
    }),
    insert(page, 'Table'),
  ]);
  if (!response.ok()) throw new Error(`Add-in plugin/execute HTTP ${response.status()}: ${await response.text()}`);
  const result = await workbookUntil(page, snapshot =>
    snapshot.sheets.some(sheet => sheet.tables.length > 0), 'record the Report Builder table');
  const [table] = result.sheets.flatMap(sheet => sheet.tables);
  return { wire: await response.text(), table };
}

async function runMatrix(config: Matrix) {
  const browser = await chromium.launch({ executablePath: config.executable || undefined });
  try {
    const context = await browser.newContext({ locale: 'en-GB', ignoreHTTPSErrors: !config.verifyTls });
    if (config.agent) {
      const page = await context.newPage();
      await openPane(page, config);
      return await inspectAgent(page, config, config.agent);
    }
    if (!config.queries?.length) throw new Error('Report Builder requires at least one worksheet question');
    const results = [];
    for (const query of config.queries) {
      // Each insertion uses a fresh report layout and an empty worksheet.
      const page = await context.newPage();
      await openPane(page, config);
      results.push(await recordTable(page, query, config.session.model));
      await page.close();
    }
    return results;
  } finally {
    await browser.close();
  }
}

runJsonInput(runMatrix);
