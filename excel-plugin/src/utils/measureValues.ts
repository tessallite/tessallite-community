import { CELL_MESSAGES } from './cellMessages';
import type { ExecuteResponse } from '../types/tessallite';
import { decimalText as decimalMeasureText } from '@tessallite/shared-ui/utils/dataType';
import { excelDecimalNumber as spreadsheetDecimalNumber } from '@tessallite/shared-ui/utils/spreadsheetLiteral';

export { decimalMeasureText };

export function unsafeWholeNumber(value: unknown): boolean {
  return typeof value === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value);
}

/** Convert a declared decimal to a native Excel number, allowing rounding when requested. */
export function excelDecimalNumber(value: string, { allowRounding = false } = {}): number | undefined {
  const number = spreadsheetDecimalNumber(value, { allowRounding });
  // Trailing zeros can keep an identifier under the digit limit without making it safe as a number.
  if (number !== undefined && !allowRounding && unsafeWholeNumber(number)) {
    return undefined;
  }
  return number;
}

/** Preserve an integer dimension's identity when Excel cannot store it exactly. */
export function excelNumericDimensionValue(value: number): number | string {
  if (!Number.isInteger(value)) return value;
  const text = String(value);
  return excelDecimalNumber(text) === value ? value : text;
}

/** Older routers lack the pre-rounding classification. Keep their conservative refusal. */
export function unsafeMeasureCell(
  result: Pick<ExecuteResponse, 'data' | 'unsafe_whole_numbers'>, index: number, measure: string,
): boolean {
  return result.unsafe_whole_numbers == null
    ? unsafeWholeNumber(result.data[index][measure])
    : result.unsafe_whole_numbers[index]?.includes(measure) ?? false;
}

// A fractional KPI can round to an integer in Excel. Check the original
// decimal scale before treating that rounded result as a whole-number input.
export function kpiFormulaNumber(value: number | string): number {
  if (typeof value === 'number') {
    if (unsafeWholeNumber(value)) throw new Error(CELL_MESSAGES.precisionLoss);
    if (!Number.isFinite(value)) throw new Error(CELL_MESSAGES.kpiEvaluationFailed);
    return value;
  }
  const number = excelDecimalNumber(value, { allowRounding: true });
  if (number === undefined) throw new Error(CELL_MESSAGES.kpiEvaluationFailed);
  if (!unsafeWholeNumber(number)) return number;
  const [mantissa, exponent = '0'] = value.trim().split(/[eE]/);
  const fraction = mantissa.split('.')[1] ?? '';
  const scale = fraction.length - Number(exponent);
  if (scale > 0 && /[1-9]/.test(mantissa.replace('.', '').slice(-scale))) return number;
  throw new Error(CELL_MESSAGES.precisionLoss);
}
