/**
 * Task-pane signal used to start a bounded custom-functions binding probe.
 *
 * The custom-functions runtime owns the heartbeat write. The task pane only
 * signals a user-initiated formula write and reads the acknowledgement, so it
 * cannot manufacture a positive binding result itself.
 */
export const FORMULA_ATTEMPT_EVENT = 'tessallite:formula-attempt';

export const FORMULA_BINDING_PROBE_TIMEOUT_MS = 5_000;
export const FORMULA_BINDING_PROBE_POLL_MS = 250;

/**
 * A minimal Office.js range shape used by the formula-write guard. `load` and
 * `values` are the real Excel.Range members; test doubles may omit them.
 */
export interface FormulaWriteRange {
  formulas: unknown;
  values?: unknown;
  load?: (propertyNames: string) => unknown;
}

/** Detail carried by the formula-attempt event: the cells just written. */
export interface FormulaAttemptDetail {
  range: FormulaWriteRange;
  formulas: readonly (readonly string[])[];
}

/** The value Excel shows when a formula names a function it has not bound. */
const UNBOUND_FUNCTION_VALUE = '#NAME?';

const TESSALLITE_CUSTOM_FUNCTION = /\bTESSALLITE\.[A-Z][A-Z0-9_]*\s*\(/i;

/**
 * Only formulas in the TESSALLITE namespace execute the custom-functions
 * runtime and can produce the post-context heartbeat used by Bug-10155.
 * Native CUBE/CUBESET/CUBEKPI formulas must never start that probe.
 */
export function isTessalliteCustomFunctionFormula(formula: string): boolean {
  return TESSALLITE_CUSTOM_FUNCTION.test(formula);
}

export function notifyFormulaAttempt(detail?: FormulaAttemptDetail): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent<FormulaAttemptDetail | undefined>(
    FORMULA_ATTEMPT_EVENT,
    { detail },
  ));
}

/**
 * Bug-10155 (reopened 2026-09-29): queue a read of the written cells in the
 * writer's own batch, AFTER the formula assignment. Excel resolves a function
 * name when the formula is entered, so once the writer syncs, an unbound
 * TESSALLITE function reads `#NAME?` while a bound one reads its value or a
 * pending marker (`#BUSY!` / `#GETTING_DATA`). Reusing the writer's batch adds
 * no Excel.run of its own and never writes to the workbook.
 */
function loadWrittenValues(range: FormulaWriteRange): void {
  try {
    range.load?.('values');
  } catch { /* best-effort: an unreadable range keeps the probe neutral */ }
}

/** Write one formula and signal only when that formula can acknowledge. */
export function writeFormulaWithBindingProbe(
  range: FormulaWriteRange,
  formula: string,
): void {
  const formulas = [[formula]];
  range.formulas = formulas;
  if (isTessalliteCustomFunctionFormula(formula)) {
    loadWrittenValues(range);
    notifyFormulaAttempt({ range, formulas });
  }
}

/** Write a formula matrix and signal once when any cell can acknowledge. */
export function writeFormulaMatrixWithBindingProbe(
  range: FormulaWriteRange,
  formulas: readonly (readonly string[])[],
): void {
  range.formulas = formulas;
  if (formulas.some(row => row.some(isTessalliteCustomFunctionFormula))) {
    loadWrittenValues(range);
    notifyFormulaAttempt({ range, formulas });
  }
}

/**
 * True only when the written cells PROVE the functions are unbound: a cell the
 * pane just filled with a TESSALLITE formula reads `#NAME?`. A missing detail,
 * values not yet synced, or any other value (a number, `#BUSY!`, a context
 * error from an executing function) is not evidence of unbinding, so a lazy,
 * slow or idle custom-functions runtime never raises the re-insert warning.
 * Cells holding other formulas are ignored: a native CUBEVALUE reads `#NAME?`
 * for an unknown connection, which says nothing about the custom functions.
 */
export function writtenCellsShowUnboundFunctions(detail: FormulaAttemptDetail | undefined): boolean {
  if (!detail) return false;
  let values: unknown;
  try {
    values = detail.range.values;
  } catch {
    return false; // PropertyNotLoaded: the writer has not synced (or failed).
  }
  if (!Array.isArray(values)) return false;
  return detail.formulas.some((row, r) => row.some((formula, c) => {
    if (!isTessalliteCustomFunctionFormula(formula)) return false;
    const cell = (values as unknown[][])[r]?.[c];
    return typeof cell === 'string' && cell.trim().toUpperCase() === UNBOUND_FUNCTION_VALUE;
  }));
}
