import { renderHook } from '@testing-library/react';
/**
 * Bug-10302: drill-through on an Agent-inserted table and on a cross-tab.
 *
 * `App.handleInsertTable` (the Agent's "Insert Table") wrote no measureColumns
 * or dimensionColumns, so "Drill through selected cell" always answered
 * "Drill-through is unavailable because this cell does not contain a resolvable
 * measure id" — the demo step could not succeed. A Report Builder cross-tab
 * omits those maps deliberately (its composite headers have no 1:1 title
 * mapping, F-025-15) but produced the same misleading message.
 *
 * Two distinct header vocabularies had to be reconciled: the Report Builder
 * writes annotation TITLES as headers (pivotZoneResult), while an Agent-inserted
 * table writes the query result's own column keys, which are the TECHNICAL
 * names. Each insert writes mappings for its own headers.
 *
 * Test escape: `drillMetadata.test.ts` only covered the Report Builder's title
 * vocabulary, and no test inserted an Agent table and then read the metadata
 * back through the real named-item path.
 * Guard: this file (annotation ids, both key vocabularies, the real
 * setTableMetadata -> resolveCellContext round trip, and the cross-tab reason).
 * Tier: T1.
 */
import { describe, it, expect, afterEach } from 'vitest';
import type { TurnResponse } from '@tessallite/shared-ui';
import { useExcel } from '../hooks/useExcel';
import { buildAnnotationFromCitations } from '../utils/excelCharts';
import { buildTableDrillMetadata, resultDrillColumns } from '../utils/drillMetadata';
import { resolveCellContext, buildDrillRequestContext } from '../utils/cellContext';
import {
  setTableMetadata, invalidateMetadataCache, type TableMetadata,
} from '../utils/workbookMetadata';

const MEASURE_ID = 'e8d1d940-8e87-447e-952d-6e5f97165f0c';
const DIMENSION_ID = '6bb74b26-f1e3-451e-bc71-b4fe868de6ae';

/** A turn's citations, in the shape the agent service stores them. */
const citations = [
  { kind: 'measure', id: MEASURE_ID, name: 'base_amount', display_name: 'base amount' },
  { kind: 'dimension', id: DIMENSION_ID, name: 'city_name', display_name: 'city name' },
] as unknown as TurnResponse['citations'];

/** The Agent insert path's headers: the query result's own column keys. */
const agentHeaders = ['city_name', 'base_amount'];

afterEach(() => {
  delete (globalThis as Record<string, unknown>).Excel;
});

describe('Bug-10302: an Agent-inserted table carries drill metadata', () => {
  it('keeps the citation id on the annotation so no second fetch is needed', () => {
    const annotation = buildAnnotationFromCitations(citations);
    expect(annotation?.measures?.base_amount.id).toBe(MEASURE_ID);
    expect(annotation?.dimensions?.city_name.id).toBe(DIMENSION_ID);
  });

  it('resolves the measure UUID from the annotation alone (no measures list)', () => {
    const annotation = buildAnnotationFromCitations(citations);
    const drill = buildTableDrillMetadata(annotation, resultDrillColumns(agentHeaders, annotation), agentHeaders);
    // Keyed by the technical name, which IS the Agent table's header.
    expect(drill.measureColumns.base_amount).toBe(MEASURE_ID);
    expect(drill.dimensionColumns.city_name).toBe('city_name');
  });

  it('every inserted header resolves to a drill mapping', () => {
    const annotation = buildAnnotationFromCitations(citations);
    const drill = buildTableDrillMetadata(annotation, resultDrillColumns(agentHeaders, annotation), agentHeaders);
    for (const header of agentHeaders) {
      expect(
        drill.measureColumns[header] ?? drill.dimensionColumns[header],
      ).toBeDefined();
    }
  });

  it('does not invent a measure id when the citation carries none', () => {
    const annotation = buildAnnotationFromCitations([
      { kind: 'measure', name: 'base_amount', display_name: 'base amount' },
    ] as unknown as TurnResponse['citations']);
    const headers = ['base_amount'];
    const drill = buildTableDrillMetadata(annotation, resultDrillColumns(headers, annotation), headers);
    expect(drill.measureColumns).toEqual({});
  });

  it('drills a cell of the inserted table through the real metadata round trip', async () => {
    const { installExcelShim } = await import('../../tests-harness/lib/excelShim');
    const shim = installExcelShim(['Sheet1']);
    try {
      invalidateMetadataCache();
      const annotation = buildAnnotationFromCitations(citations);
      const columns = resultDrillColumns(agentHeaders, annotation);
      const drill = buildTableDrillMetadata(annotation, columns, agentHeaders);
      const { result } = renderHook(() => useExcel());
      const records = [{ city_name: null, base_amount: 40 }, { city_name: '', base_amount: 50 }];
      await result.current.insertTable(agentHeaders, [['', 40], ['', 50]], { useActiveCell: true }, {
        ...drill,
        projectId: 'proj-1',
        modelId: 'model-1',
        personaId: 'persona-1',
        drillExecution: { persona: 'persona-1', filters: [] },
        conversationId: 'conv-1',
        columnHeaders: agentHeaders,
        drillCoordinates: { columns, rows: records },
      });
      invalidateMetadataCache();

      const missing = await resolveCellContext('Sheet1!B2', 40, '');
      expect(missing.measureId).toBe(MEASURE_ID);
      expect(missing.unavailableReason).toBeUndefined();
      expect(buildDrillRequestContext(missing)).toMatchObject({
        persona_id: 'persona-1',
        grouping_levels: [{ column: 'city_name', op: 'is_null', value: null }],
      });
      const empty = await resolveCellContext('Sheet1!B3', 50, '');
      expect(empty.groupingLevels).toEqual([{ column: 'city_name', op: 'eq', value: '' }]);

    } finally {
      shim.restore();
    }
  });
});

describe('Bug-10302: a cross-tab table states why drill is unavailable', () => {
  // The provenance record lives on an Excel table at A1 with these headers.
  function addTable(shim: { workbook: { sheet(name: string): unknown } }, rows: number, headers: string[]) {
    const sheet = shim.workbook.sheet('Sheet1') as {
      getRangeByIndexes(r: number, c: number, h: number, w: number): { values: unknown[][] };
      tables: unknown;
    };
    sheet.getRangeByIndexes(0, 0, 1, headers.length).values = [headers];
    (sheet.tables as { add(range: unknown, hasHeaders: boolean): unknown })
      .add(sheet.getRangeByIndexes(0, 0, rows, headers.length), true);
  }

  it('reports the producer reason instead of "no resolvable measure id"', async () => {
    const { installExcelShim } = await import('../../tests-harness/lib/excelShim');
    const shim = installExcelShim(['Sheet1']);
    try {
      invalidateMetadataCache();
      // A pivoted Report Builder table: composite headers, no per-cell maps.
      addTable(shim, 4, ['city name', 'Q1 — base amount', 'Q2 — base amount']);
      await setTableMetadata('Sheet1!A1:C4', {
        projectId: 'proj-1',
        modelId: 'model-1',
        columnHeaders: JSON.stringify(['city name', 'Q1 — base amount', 'Q2 — base amount']),
        drillUnavailableReason: 'pivoted_cross_tab',
        pluginVersion: '1.0.0',
        timestamp: '2026-09-23T00:00:00Z',
      } as unknown as TableMetadata);
      invalidateMetadataCache();

      const ctx = await resolveCellContext('Sheet1!B2', 1234, '');
      expect(ctx.type).toBe('plugin-table');
      expect(ctx.measureId).toBeUndefined();
      expect(ctx.unavailableReason).toBe('pivoted_cross_tab');
    } finally {
      shim.restore();
    }
  });

  it('a resolvable measure still wins over the marker', async () => {
    const { installExcelShim } = await import('../../tests-harness/lib/excelShim');
    const shim = installExcelShim(['Sheet1']);
    try {
      invalidateMetadataCache();
      addTable(shim, 3, agentHeaders);
      await setTableMetadata('Sheet1!A1:B3', {
        projectId: 'proj-1',
        modelId: 'model-1',
        columnHeaders: JSON.stringify(agentHeaders),
        measureColumns: JSON.stringify({ base_amount: MEASURE_ID }),
        drillPopulation: JSON.stringify({ persona: null, filters: [], dimensionColumns: {} }),
        drillUnavailableReason: 'pivoted_cross_tab',
        pluginVersion: '1.0.0',
        timestamp: '2026-09-23T00:00:00Z',
      } as unknown as TableMetadata);
      invalidateMetadataCache();

      const ctx = await resolveCellContext('Sheet1!B2', 1234, '');
      expect(ctx.measureId).toBe(MEASURE_ID);
      expect(ctx.unavailableReason).toBeUndefined();
    } finally {
      shim.restore();
    }
  });
});
