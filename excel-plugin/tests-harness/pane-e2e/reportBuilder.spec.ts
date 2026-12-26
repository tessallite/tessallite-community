/**
 * Report Builder, driven through the REAL pane in headless Chromium.
 *
 * Every check here is "a user clicked these controls; what is now in the
 * workbook, and are the numbers NUMBERS?". The pane, the server and the HTTP
 * in between are all real; only Excel is modelled, by the recording shim.
 */
import { expect, test } from '@playwright/test';

import { paneFixtures } from './fixtures.mjs';
import { openPane, waitForLibraries, addToZone, insert, search, workbook, workbookUntil, toastText } from './pane';

test.describe('Report Builder', () => {
  test('loads signed in under the test profile, with no login screen', async ({ page }) => {
    const fx = await paneFixtures();
    await openPane(page);
    await waitForLibraries(page);

    const storage = await page.evaluate(() => window.__tsl.storage());
    expect(storage.tessallite_jwt, 'the test profile did not obtain a session').toBeTruthy();
    // The PRESET model, not simply the first the project happens to list —
    // which on the demo stack is a different model entirely.
    const scope = JSON.parse(storage[`tessallite_workbook_scope:${storage.tessallite_scope_workbook}`]);
    expect(scope.modelContext.modelId).toBe(fx.model.id);
  });

  test('inserts a local PivotTable whose measure cells are numbers (Bug-9876)', async ({ page }) => {
    const fx = await paneFixtures();
    await openPane(page);
    await waitForLibraries(page);

    await addToZone(page, fx.measure.name, 'Values');
    await addToZone(page, fx.dimension.name, 'Rows');
    await insert(page, 'Pivot');

    const wb = await workbookUntil(
      page,
      w => w.sheets.some(s => s.pivotTables.length > 0),
      'contain a PivotTable',
    );

    const dataSheet = wb.sheets.find(s => s.name === 'Pivot Data');
    expect(dataSheet, 'the backing data sheet was not created').toBeTruthy();
    expect(dataSheet!.visibility, 'the backing sheet must be hidden').toBe('Hidden');

    const table = dataSheet!.tables[0];
    expect(table, 'no _tsl_data_* table was created').toBeTruthy();
    expect(table.name).toBe('_tsl_data_Pivot_Data');
    expect(table.bodyRows.length).toBeGreaterThan(0);

    // The backing table carries the FRIENDLY headers the user sees in the
    // PivotTable field list, not the technical column names.
    const measureCol = table.headers.indexOf(fx.measure.name);
    const dimCol = table.headers.indexOf(fx.dimension.name);
    expect(
      measureCol,
      `"${fx.measure.name}" is not a column of the backing table (${table.headers.join(', ')})`,
    ).toBeGreaterThanOrEqual(0);
    expect(dimCol, `"${fx.dimension.name}" is not a column of the backing table`).toBeGreaterThanOrEqual(0);

    // Bug-9876: every measure cell must be a JS number. A text column makes
    // the PivotTable COUNT instead of SUM — a wrong number, no error anywhere.
    for (const row of table.bodyRows) {
      expect(
        typeof row[measureCol],
        `measure cell ${JSON.stringify(row[measureCol])} reached the workbook as ${typeof row[measureCol]}`,
      ).toBe('number');
      // The dimension column must stay text: a member caption coerced to a
      // number turns a row label into a value Excel will happily aggregate.
      expect(typeof row[dimCol]).toBe('string');
    }

    const pivotSheet = wb.sheets.find(s => s.pivotTables.length > 0)!;
    const pivot = pivotSheet.pivotTables[0];
    expect(pivot.name).toBe('TessalliteLocalPivot');
    expect(pivot.row).toEqual([fx.dimension.name]);
    expect(pivot.data).toEqual([fx.measure.name]);

    // Provenance: the insert leaves a named item behind.
    expect(wb.ops.filter(o => o.op === 'names.add').length).toBeGreaterThan(0);
  });

  test('a long filter keeps Clear layout inside the pane (Bug-13233)', async ({ page }) => {
    const fx = await paneFixtures();
    await openPane(page);
    await waitForLibraries(page);

    await addToZone(page, fx.measure.name, 'Values');
    await addToZone(page, fx.dimension.name, 'Filter');

    // The owner's case: forty non-Latin values, far wider than any pane.
    const longValues = Array.from({ length: 40 }, (_, i) => `東京都渋谷区テスト${i}`).join(', ');
    await page.getByRole('button', { name: fx.dimension.name, exact: true }).click();
    await page.getByRole('combobox', { name: 'Operator' }).click();
    await page.getByRole('option', { name: 'In Set', exact: true }).click();
    await page.getByLabel('Values (comma-separated)').fill(longValues);
    await page.getByRole('button', { name: 'Apply', exact: true }).click();
    await expect(page.getByRole('dialog')).toHaveCount(0);

    const paneWidth = page.viewportSize()!.width;
    const clear = page.getByRole('button', { name: 'Clear report layout' });
    await expect(clear).toBeInViewport({ ratio: 1 });
    const box = await clear.boundingBox();
    expect(box!.x + box!.width, 'Clear layout sits past the pane edge').toBeLessThanOrEqual(paneWidth);

    // The long chip itself ellipsizes inside the row, so its remove button stays reachable.
    const chip = await page.getByRole('button', { name: new RegExp(`^${fx.dimension.name} `) }).boundingBox();
    expect(chip!.x + chip!.width, 'the long filter chip runs past the pane edge').toBeLessThanOrEqual(paneWidth);
  });

  test('in a narrow pane a field keeps its name beside its type tag (Bug-13233)', async ({ page }) => {
    const fx = await paneFixtures();
    await page.setViewportSize({ width: 240, height: 900 });
    await openPane(page);
    await waitForLibraries(page);
    await search(page, fx.dimension.name);

    // The type tag gives way (ellipsis) before the field name does.
    const name = page.getByText(fx.dimension.name, { exact: true }).first();
    const nameBox = await name.boundingBox();
    expect(nameBox?.width ?? 0, 'the field name was squeezed out by its type tag').toBeGreaterThan(40);
  });
});

/**
 * The four measure classes Excel must never be allowed to re-aggregate for
 * itself. Each is a REAL measure of the fixture model, resolved from its live
 * metadata by `fixtures.mjs` rather than named in a constant, so a reseed
 * cannot quietly turn one of these into a measure of a different class and make
 * the check pass for nothing.
 */
const BLOCKED_KINDS = ['calculated', 'variant', 'semiAdditive', 'nonAdditive'] as const;

test.describe('local PivotTable refuses measures Excel would re-aggregate wrongly', () => {
  for (const kind of BLOCKED_KINDS) {
    test(`refuses a ${kind} measure, with a visible reason`, async ({ page }) => {
      const fx = await paneFixtures();
      const measure = fx.blockedMeasure(kind);
      // The demo model has no calculated measure: the server's answer then says
      // that an ordinary one is calculated and may not be added up. Everything the pane does is real.
      if (measure.declared) {
        await page.route(/\/measures\?/, async route => {
          const response = await route.fetch();
          const body = await response.json();
          for (const item of Array.isArray(body) ? body : body.items) {
            if (item.name === measure.technical) Object.assign(item, { measure_type: measure.declared, is_additive: false });
          }
          await route.fulfill({ response, json: body });
        });
      }

      await openPane(page);
      await waitForLibraries(page);

      // Only the measure: the insert actions enable on one measure, and the
      // pane's field-compatibility gating can legitimately refuse to pair a
      // non-additive measure with a given dimension — a different rule from
      // the one under test here.
      await addToZone(page, measure.name, 'Values');
      await insert(page, 'Pivot');

      const message = await toastText(page);
      expect(message).toContain('Local PivotTable cannot be inserted');
      expect(message).toContain(measure.name);

      // A refusal must write NOTHING. A partially-inserted pivot is worse than
      // no pivot: the user sees numbers and has no reason to distrust them.
      const wb = await workbook(page);
      expect(wb.sheets.some(s => s.pivotTables.length > 0), 'a refused insert still created a PivotTable').toBe(false);
      expect(wb.sheets.some(s => s.name === 'Pivot Data'), 'a refused insert still created the backing sheet').toBe(false);
      expect(wb.ops.filter(o => o.op === 'range.values'), 'a refused insert still wrote cells').toEqual([]);
    });
  }
});
