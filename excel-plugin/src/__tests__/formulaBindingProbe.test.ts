import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  FORMULA_ATTEMPT_EVENT,
  isTessalliteCustomFunctionFormula,
  writeFormulaMatrixWithBindingProbe,
  writeFormulaWithBindingProbe,
  writtenCellsShowUnboundFunctions,
} from '../utils/formulaBindingProbe';

describe('formula binding probe gating', () => {
  let range: { formulas: unknown };
  let dispatchEvent: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    range = { formulas: null };
    dispatchEvent = vi.spyOn(window, 'dispatchEvent');
  });

  afterEach(() => {
    dispatchEvent.mockRestore();
  });

  it('does not probe for native CUBE formulas', () => {
    const formulas = [
      '=CUBESET("Tessallite","[City].[All]","Cities")',
      '=CUBEVALUE("Tessallite","[Measures].[base_amount]")',
      '=CUBEVALUE("Tessallite",CUBEKPIMEMBER("Tessallite","revenue_kpi",1))',
    ];

    for (const formula of formulas) {
      expect(isTessalliteCustomFunctionFormula(formula)).toBe(false);
      writeFormulaWithBindingProbe(range, formula);
    }

    expect(dispatchEvent).not.toHaveBeenCalledWith(expect.any(Event));
    expect(range.formulas).toEqual([[formulas.at(-1)]]);
  });

  it('probes for TESSALLITE.VALUE and TESSALLITE.KPI formulas', () => {
    const formulas = [
      ['=TESSALLITE.VALUE("demo","base_amount")'],
      ['=TESSALLITE.KPI("demo","revenue_kpi")'],
    ];

    expect(isTessalliteCustomFunctionFormula(formulas[0][0])).toBe(true);
    expect(isTessalliteCustomFunctionFormula(formulas[1][0])).toBe(true);
    writeFormulaMatrixWithBindingProbe(range, formulas);

    expect(dispatchEvent).toHaveBeenCalledTimes(1);
    expect(dispatchEvent.mock.calls[0][0]).toBeInstanceOf(Event);
    expect((dispatchEvent.mock.calls[0][0] as Event).type).toBe(FORMULA_ATTEMPT_EVENT);
    expect(range.formulas).toEqual(formulas);
  });

  it('loads the written values in the writer batch after the formula assignment', () => {
    const calls: string[] = [];
    const tracked = {
      set formulas(_v: unknown) { calls.push('formulas'); },
      get formulas(): unknown { return null; },
      load: (names: string) => { calls.push(`load:${names}`); },
    };
    writeFormulaWithBindingProbe(tracked, '=TESSALLITE.VALUE("demo","base_amount")');
    expect(calls).toEqual(['formulas', 'load:values']);

    const detail = (dispatchEvent.mock.calls[0][0] as CustomEvent).detail;
    expect(detail.range).toBe(tracked);
    expect(detail.formulas).toEqual([['=TESSALLITE.VALUE("demo","base_amount")']]);
  });

  it('never loads values for native CUBE writes', () => {
    const load = vi.fn();
    writeFormulaWithBindingProbe({ formulas: null, load }, '=CUBEVALUE("Tessallite","[Measures].[x]")');
    expect(load).not.toHaveBeenCalled();
  });
});

// Bug-10155 reopened 2026-09-29: the re-insert warning needs proof of
// unbinding (#NAME? in a TESSALLITE cell), never a mere missing heartbeat.
describe('writtenCellsShowUnboundFunctions', () => {
  const kpi = '=TESSALLITE.KPI("demo","revenue_kpi")';
  const cube = '=CUBEVALUE("Tessallite","[Measures].[base_amount]")';

  it('is true only for #NAME? in a cell written with a TESSALLITE formula', () => {
    expect(writtenCellsShowUnboundFunctions({
      range: { formulas: null, values: [['#NAME?']] }, formulas: [[kpi]],
    })).toBe(true);
    expect(writtenCellsShowUnboundFunctions({
      range: { formulas: null, values: [['Revenue', '#NAME?']] }, formulas: [['Revenue', kpi]],
    })).toBe(true);
  });

  it('is false for pending, computed or executed-error values', () => {
    for (const value of ['#BUSY!', '#GETTING_DATA', 42, '#VALUE!', '#N/A', '']) {
      expect(writtenCellsShowUnboundFunctions({
        range: { formulas: null, values: [[value]] }, formulas: [[kpi]],
      })).toBe(false);
    }
  });

  it('ignores #NAME? in a native CUBE cell of a mixed write', () => {
    expect(writtenCellsShowUnboundFunctions({
      range: { formulas: null, values: [['#NAME?', 42]] }, formulas: [[cube, kpi]],
    })).toBe(false);
  });

  it('is false without evidence: no detail, or values never synced', () => {
    expect(writtenCellsShowUnboundFunctions(undefined)).toBe(false);
    const unsynced = {
      formulas: null,
      get values(): unknown { throw new Error('PropertyNotLoaded'); },
    };
    expect(writtenCellsShowUnboundFunctions({ range: unsynced, formulas: [[kpi]] })).toBe(false);
  });
});
