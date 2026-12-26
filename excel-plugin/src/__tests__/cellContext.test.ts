import { describe, it, expect, vi, afterEach } from 'vitest';
import { buildDrillRequestContext, resolveCellContext } from '../utils/cellContext';
import * as workbookMetadata from '../utils/workbookMetadata';

describe('cellContext', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    delete (globalThis as Record<string, unknown>).Excel;
  });

  // Mock Excel so the drill can read the table's live header row (row 0,
  // the table starts at A1 below) and the selected row.
  function mockExcelRow(headers: unknown[], rowValues: unknown[], dateAnchor = 36526) {
    (globalThis as Record<string, unknown>).Excel = {
      run: async (cb: (ctx: unknown) => Promise<unknown>) => {
        const sheet = {
          getRangeByIndexes: (row: number) => ({ values: [row === 0 ? headers : rowValues], load: () => {} }),
        };
        const context = {
          workbook: {
            functions: { date: () => ({ load: () => {}, value: dateAnchor }) },
            worksheets: {
              getItem: () => sheet,
              getActiveWorksheet: () => sheet,
            },
          },
          sync: async () => {},
        };
        return cb(context);
      },
    };
  }

  // The saved execution evidence that insertion and refresh publish last.
  const population = (dimensionColumns: Record<string, string>, persona: string | null = null, filters: unknown[] = []) =>
    JSON.stringify({ persona, filters, dimensionColumns });

  describe('resolveCellContext', () => {
    it('Bug-10306: a failed metadata read reports metadata_unavailable, not a plain unknown cell', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({ _metadataFetchFailed: true });
      const ctx = await resolveCellContext('Sheet1!B2', 42, '');
      expect(ctx).toEqual({ type: 'unknown', unavailableReason: 'metadata_unavailable' });
    });

    it('a table whose earlier-format record is not proved its own says so, not a plain unknown cell', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({ _legacyRecordUnproven: 'true' });
      const ctx = await resolveCellContext('Sheet1!B2', 42, '');
      expect(ctx).toEqual({ type: 'unknown', unavailableReason: 'legacy_record_unproven' });
    });

    it('Bug-10306: a genuinely empty read is still a plain unknown cell', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({});
      const ctx = await resolveCellContext('Sheet1!B2', 42, '');
      expect(ctx).toEqual({ type: 'unknown' });
    });

    it('identifies CUBEVALUE formulas', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        42,
        '=CUBEVALUE("Tessallite","[Measures].[Revenue]","[Dim].[Country].[US]")',
      );
      expect(ctx.type).toBe('cube-formula');
      expect(ctx.measureName).toBe('Revenue');
    });

    it('preserves supported CUBEVALUE member filters as drill filters', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        42,
        '=CUBEVALUE("Tessallite","[Measures].[base_amount]","[country_code].[country_code].[GB]","[fiscal_year].[fiscal_year].[2025]")',
        {
          byName: new Map([['base_amount', 'c50cbb0c-a620-4443-af34-cd92fde1c5c9']]),
          byDisplayName: new Map(),
        },
      );
      expect(ctx.type).toBe('cube-formula');
      expect(ctx.measureId).toBe('c50cbb0c-a620-4443-af34-cd92fde1c5c9');
      expect(ctx.filters).toEqual([
        { column: 'country_code', op: 'eq', value: 'GB' },
        { column: 'fiscal_year', op: 'eq', value: '2025' },
      ]);
      expect(ctx.groupingLevels).toBeUndefined();
      expect(buildDrillRequestContext(ctx, 'fallback-persona', 'v1')).toEqual({
        expected_deployed_version_id: 'v1',
        grouping_levels: [],
        filters: [
          { column: 'country_code', op: 'eq', value: 'GB' },
          { column: 'fiscal_year', op: 'eq', value: '2025' },
        ],
        persona_id: 'fallback-persona',
      });
    });

    it('marks CUBEVALUE drill unavailable when filter context is unrecoverable', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        42,
        '=CUBEVALUE("Tessallite","[Measures].[base_amount]",A1)',
        {
          byName: new Map([['base_amount', 'c50cbb0c-a620-4443-af34-cd92fde1c5c9']]),
          byDisplayName: new Map(),
        },
      );
      expect(ctx.type).toBe('cube-formula');
      expect(ctx.measureId).toBe('c50cbb0c-a620-4443-af34-cd92fde1c5c9');
      expect(ctx.unavailableReason).toBe('cube_filter_context_unrecoverable');
      expect(ctx.drillFilters).toBeUndefined();
      expect(ctx.filters).toBeUndefined();
    });

    it('identifies CUBEMEMBER formulas', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        'US',
        '=CUBEMEMBER("Tessallite","[Dim].[Country].[US]")',
      );
      expect(ctx.type).toBe('cube-formula');
    });

    it('returns unknown for regular formulas', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        42,
        '=SUM(B1:B10)',
      );
      expect(ctx.type).toBe('unknown');
    });

    it('returns unknown for empty cells', async () => {
      const ctx = await resolveCellContext(
        'Sheet1!A1',
        null,
        '',
      );
      expect(ctx.type).toBe('unknown');
    });
  });

  describe('plugin-table drill coordinates (F-025-06)', () => {
    it('resolves the measure UUID and the row dimension coordinates', async () => {
      // measureColumns maps a TITLE to the measure UUID (the F-025-06 fix);
      // dimensionColumns maps a TITLE to the dimension semantic name.
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
        projectId: 'p1',
        modelId: 'm1',
        drillPopulation: population({ Country: 'country_code' }, 'persona-3',
          [{ dimension: 'status', operator: 'in', values: ['completed'] }]),
        personaId: 'persona-3', deployedVersionId: 'A1', factGroupId: 'sales',
        columnHeaders: JSON.stringify(['Country', 'Base Amount']),
        measureColumns: JSON.stringify({ 'Base Amount': 'c50cbb0c-a620-4443-af34-cd92fde1c5c9' }),
        dimensionColumns: JSON.stringify({ Country: 'country_code' }),
        // _tableStart is a synthetic key getTableMetadata adds.
        _tableStart: 'A1',
      } as unknown as Partial<workbookMetadata.TableMetadata>);
      // Selected cell B2 (the Base Amount value on the GB row); row values are
      // [Country, Base Amount] = ['GB', 12749].
      mockExcelRow(['Country', 'Base Amount'], ['GB', 12749]);

      const ctx = await resolveCellContext('Sheet1!B2', 12749, '');
      expect(ctx.type).toBe('plugin-table');
      // measureId is the UUID — not the measure name (the old 422 cause).
      expect(ctx.measureId).toBe('c50cbb0c-a620-4443-af34-cd92fde1c5c9');
      expect(ctx.measureName).toBe('Base Amount');
      // Coordinates captured as {column, op, value} drill filters.
      expect(ctx.drillFilters).toEqual([
        { column: 'country_code', op: 'eq', value: 'GB' },
      ]);
      expect(ctx.groupingLevels).toEqual([
        { column: 'country_code', op: 'eq', value: 'GB' },
      ]);
      expect(buildDrillRequestContext(ctx, 'pane', 'B1', 'other')).toEqual({
        expected_deployed_version_id: 'A1', fact_group_id: 'sales',
        grouping_levels: [
          { column: 'country_code', op: 'eq', value: 'GB' },
        ],
        filters: [{ column: 'status', op: 'in', value: ['completed'] }],
        persona_id: 'persona-3',
      });
      expect(ctx.personaId).toBe('persona-3');
    });

    it('takes the row grouping from the saved population and refuses when it cannot be proved', async () => {
      const metadata: Partial<workbookMetadata.TableMetadata> & { _tableStart: string } = {
        projectId: 'p1', modelId: 'm1', personaId: 'persona-3', deployedVersionId: 'A1', _tableStart: 'A1',
        drillPopulation: population({ Country: 'country_code' }, 'persona-3',
          [{ dimension: 'status', operator: 'in', values: ['completed'] }]),
        columnHeaders: JSON.stringify(['Country', 'Base Amount']),
        measureColumns: JSON.stringify({ 'Base Amount': 'amount-id' }),
      };
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue(metadata);
      mockExcelRow(['Country', 'Base Amount'], ['GB', 100]);
      const read = () => resolveCellContext('Sheet1!B2', 100, '');

      // The separately stored map was lost: the population still names Country.
      expect(buildDrillRequestContext(await read(), 'pane')).toMatchObject({
        grouping_levels: [{ column: 'country_code', op: 'eq', value: 'GB' }],
        filters: [{ column: 'status', op: 'in', value: ['completed'] }],
      });
      // A population without its grouping, or a stored map that disagrees, is not evidence.
      for (const [raw, stored] of [
        [JSON.stringify({ persona: 'persona-3', filters: [] }), undefined],
        [metadata.drillPopulation, JSON.stringify({})],
        [metadata.drillPopulation, JSON.stringify({ Country: 'region' })],
        [population({ Region: 'region' }, 'persona-3'), undefined],
        [undefined, JSON.stringify({ Country: 'country_code' })],
      ] as const) {
        vi.mocked(workbookMetadata.getTableMetadata).mockResolvedValue({ ...metadata, drillPopulation: raw, dimensionColumns: stored });
        const refused = await read();
        expect(refused.measureId).toBeUndefined();
        expect(refused.unavailableReason).toBeTruthy();
        expect(refused.groupingLevels).toBeUndefined();
      }
    });

    it('keeps base-model filters without displayed dimensions and refuses missing or unsupported evidence', async () => {
      const metadata: Partial<workbookMetadata.TableMetadata> & { _tableStart: string } = {
        projectId: 'p1', modelId: 'm1', _tableStart: 'A1', deployedVersionId: 'v1', columnHeaders: '["Amount"]',
        measureColumns: '{"Amount":"amount"}', drillPopulation: population({}, null, [
          { dimension: 'status', operator: 'in', values: ['', 'completed'] },
          { dimension: 'quantity', operator: 'between', value: [0, 10] },
          { dimension: 'deleted', operator: 'is_null' },
          { dimension: 'returned', operator: 'eq', values: [false] },
        ]) };
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue(metadata);
      mockExcelRow(['Amount'], [100]);
      const read = () => resolveCellContext('Sheet1!A2', 100, '');
      expect(buildDrillRequestContext(await read(), 'east')).toMatchObject({
        expect_base_persona: true, grouping_levels: [], filters: [
          { column: 'status', op: 'in', value: ['', 'completed'] },
          { column: 'quantity', op: 'between', value: [0, 10] },
          { column: 'deleted', op: 'is_null', value: null },
          { column: 'returned', op: 'eq', value: false },
        ],
      });
      for (const raw of [undefined, '', '{', population({}, null, [{ dimension: 'status', operator: 'not_in', values: ['cancelled'] }])]) {
        metadata.drillPopulation = raw;
        expect(await read()).toMatchObject({ measureId: undefined, unavailableReason: 'drill_population_unavailable' });
      }
    });

    it('drills on native dates and timestamps using the original coordinate types', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
        projectId: 'p1',
        columnHeaders: JSON.stringify(['First ordered', 'Last ordered', 'Order code', 'Amount']),
        dimensionColumns: JSON.stringify({ 'First ordered': 'start_date', 'Last ordered': 'end_at', 'Order code': 'code' }),
        drillPopulation: population({ 'First ordered': 'start_date', 'Last ordered': 'end_at', 'Order code': 'code' }),
        measureColumns: JSON.stringify({ Amount: 'amount-id' }),
        dateTypes: JSON.stringify(['date', 'zoned-timestamp', null, null]),
        _tableStart: 'A1',
      } as Partial<workbookMetadata.TableMetadata>);
      mockExcelRow(['First ordered', 'Last ordered', 'Order code', 'Amount'], [43830, 43830.5, '2024-01-01', 42], 35064);

      const ctx = await resolveCellContext('Sheet1!D2', 42, '');
      expect(ctx.groupingLevels).toEqual([
        { column: 'start_date', op: 'eq', value: '2024-01-01' },
        { column: 'end_at', op: 'eq', value: '2024-01-01T12:00:00.000Z' },
        { column: 'code', op: 'eq', value: '2024-01-01' },
      ]);
    });

    it.each(['', null, undefined])('refuses a legacy worksheet row with an ambiguous coordinate (%s)', async blank => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
        projectId: 'p1',
        columnHeaders: JSON.stringify(['Country', 'Customer', 'Amount']),
        dimensionColumns: JSON.stringify({ Country: 'country', Customer: 'customer' }),
        drillPopulation: population({ Country: 'country', Customer: 'customer' }),
        measureColumns: JSON.stringify({ Amount: 'amount-id' }),
        _tableStart: 'A1',
      } as Partial<workbookMetadata.TableMetadata>);
      mockExcelRow(['Country', 'Customer', 'Amount'], ['GB', blank, 42]);

      const ctx = await resolveCellContext('Sheet1!C2', 42, '');
      expect(ctx.unavailableReason).toBe('drill_coordinate_unavailable');
      expect(ctx.groupingLevels).toBeUndefined();
    });

    it('does not capture the header row as a coordinate', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
        projectId: 'p1',
        modelId: 'm1',
        columnHeaders: JSON.stringify(['Country', 'Base Amount']),
        measureColumns: JSON.stringify({ 'Base Amount': 'meas-uuid' }),
        dimensionColumns: JSON.stringify({ Country: 'country_code' }),
        _tableStart: 'A1',
      } as unknown as Partial<workbookMetadata.TableMetadata>);
      mockExcelRow(['Country', 'Base Amount'], ['Country', 'Base Amount']);
      // Selecting the header cell A1 (same row as table start) yields no coords.
      const ctx = await resolveCellContext('Sheet1!A1', 'Country', '');
      expect(ctx.drillFilters).toBeUndefined();
    });
  });

  describe('drill follows the table as it is now', () => {
    it('refuses the drill when a column inserted inside the table moved the stored columns', async () => {
      vi.spyOn(workbookMetadata, 'getTableMetadata').mockResolvedValue({
        projectId: 'p1',
        columnHeaders: JSON.stringify(['Country', 'Revenue', 'Cost']),
        measureColumns: JSON.stringify({ Revenue: 'revenue-id', Cost: 'cost-id' }),
        dimensionColumns: JSON.stringify({ Country: 'country' }),
        drillPopulation: population({ Country: 'country' }),
        _tableStart: 'A1',
      } as Partial<workbookMetadata.TableMetadata>);
      // The user inserted "Notes" between Country and Revenue: C2 now shows
      // Revenue, where the stored layout says Cost.
      mockExcelRow(['Country', 'Notes', 'Revenue', 'Cost'], ['GB', 'n', 100, 40]);

      const ctx = await resolveCellContext('Sheet1!C2', 100, '');
      expect(ctx.measureId).toBeUndefined();
      expect(ctx.groupingLevels).toBeUndefined();
      expect(ctx.unavailableReason).toBe('drill_coordinate_unavailable');
    });

    it('drills the column the user selected after a column was inserted before the table', async () => {
      const { installExcelShim } = await import('../../tests-harness/lib/excelShim');
      const { setTableMetadata, invalidateMetadataCache } = await import('../utils/workbookMetadata');
      const shim = installExcelShim(['Sheet1']);
      try {
        invalidateMetadataCache();
        const sheet = shim.workbook.sheet('Sheet1')!;
        sheet.getRangeByIndexes(0, 0, 3, 3).values = [
          ['Country', 'Revenue', 'Cost'], ['GB', 100, 40], ['FR', 80, 30],
        ];
        const table = (sheet.tables as unknown as { add(range: unknown, headers: boolean): { range: unknown } })
          .add(sheet.getRangeByIndexes(0, 0, 3, 3), true);
        await setTableMetadata('Sheet1!A1:C3', {
          projectId: 'proj-1',
          modelId: 'model-1',
          columnHeaders: JSON.stringify(['Country', 'Revenue', 'Cost']),
          measureColumns: JSON.stringify({ Revenue: 'revenue-id', Cost: 'cost-id' }),
          dimensionColumns: JSON.stringify({ Country: 'country' }),
          drillPopulation: population({ Country: 'country' }),
          pluginVersion: '1.0.0',
          timestamp: '2026-12-08T00:00:00Z',
        } as unknown as workbookMetadata.TableMetadata);

        // Insert a column before the table: everything moves one column right.
        sheet.getRangeByIndexes(0, 0, 3, 4).values = [
          ['', 'Country', 'Revenue', 'Cost'], ['', 'GB', 100, 40], ['', 'FR', 80, 30],
        ];
        table.range = sheet.getRangeByIndexes(0, 1, 3, 3);

        const revenue = await resolveCellContext('Sheet1!C2', 100, '');
        expect(revenue.measureId).toBe('revenue-id');
        expect(revenue.groupingLevels).toEqual([{ column: 'country', op: 'eq', value: 'GB' }]);
        // B2 is now the Country column, not a measure.
        const country = await resolveCellContext('Sheet1!B2', 'GB', '');
        expect(country.measureId).toBeUndefined();
      } finally {
        shim.restore();
      }
    });
  });

  describe('Bug-9886: drill-through on a cell of a table the add-in just inserted', () => {
    // Deliberately does NOT mock getTableMetadata. Bug-9886's root cause was
    // never in this real read path (setTableMetadata -> getTableMetadata's
    // named-item read -> resolvePluginTableContext) -- every other test in
    // this file mocks getTableMetadata and hands `_tableStart` in directly,
    // which is exactly the test escape the bug called out: it never exercises
    // the real named-item write/read a live insert depends on. This guard
    // runs the real recording Office.js shim end to end instead.
    it('resolves a measureId for a mid-table cell using the real named-item read path', async () => {
      const { installExcelShim } = await import('../../tests-harness/lib/excelShim');
      const { setTableMetadata, invalidateMetadataCache } = await import('../utils/workbookMetadata');

      const shim = installExcelShim(['Sheet1']);
      try {
        invalidateMetadataCache();
        // Mirrors the Bug-9886 repro exactly: a Report Builder table at
        // Sheet1!A1:B8 with a dimension column and a measure column.
        const sheet = shim.workbook.sheet('Sheet1')!;
        sheet.getRangeByIndexes(0, 0, 1, 2).values = [['card entry mode name', 'transaction amount']];
        (sheet.tables as unknown as { add(range: unknown, headers: boolean): unknown })
          .add(sheet.getRangeByIndexes(0, 0, 8, 2), true);
        await setTableMetadata('Sheet1!A1:B8', {
          projectId: 'proj-1',
          modelId: 'model-1',
          columnHeaders: JSON.stringify(['card entry mode name', 'transaction amount']),
          measureColumns: JSON.stringify({ 'transaction amount': '06151172-4d41-44a3-aca8-44f819a0ce14' }),
          dimensionColumns: JSON.stringify({ 'card entry mode name': 'card_entry_mode_name' }),
          drillPopulation: population({ 'card entry mode name': 'card_entry_mode_name' }),
          pluginVersion: '1.0.0',
          timestamp: '2026-07-27T00:00:00Z',
        } as unknown as workbookMetadata.TableMetadata);
        invalidateMetadataCache();

        await Excel.run(async context => {
          context.workbook.worksheets.getItem('Sheet1').getRangeByIndexes(1, 0, 1, 2).values = [['DEBIT', 123]];
          await context.sync();
        });

        // B2: the measure column, first data row -- not the table's start cell.
        const ctx = await resolveCellContext('Sheet1!B2', 123, '');
        expect(ctx.type).toBe('plugin-table');
        expect(ctx.measureName).toBe('transaction amount');
        expect(ctx.measureId).toBe('06151172-4d41-44a3-aca8-44f819a0ce14');
      } finally {
        shim.restore();
      }
    });
  });

});
