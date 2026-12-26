import { describe, it, expect } from 'vitest';
import { formatToExcelFormat } from '../utils/excelNumberFormat';

/** Bug-13145: production insertion uses the declared measure presentation. */
describe('format token mapping', () => {
  it.each([
    ['percent', '0%'],
    ['percent_2dp', '0.00%'],
    ['integer', '#,##0'],
    ['decimal_0', '#,##0'],
    ['decimal_1', '#,##0.0'],
    ['decimal_2dp', '#,##0.00'],
    ['decimal_3', '#,##0.000'],
    ['decimal_4', '#,##0.0000'],
    ['decimal_5', '#,##0.00000'],
    ['decimal_6', '#,##0.000000'],
  ])('maps declared %s presentation to %s', (token, expected) => {
    expect(formatToExcelFormat(token)).toBe(expected);
  });

  it.each([
    ['currency_eur', '#,##0.00 €'],
    ['currency_gbp', '£#,##0.00'],
    ['percent_1dp', '0.0%'],
    ['number', '#,##0'],
    ['decimal', '#,##0.00'],
    ['decimal_1dp', '#,##0.0'],
    ['decimal_3dp', '#,##0.000'],
    ['date', 'yyyy-mm-dd'],
    ['datetime', 'yyyy-mm-dd hh:mm:ss'],
    ['time', 'hh:mm:ss'],
    ['quantity', '#,##0'],
  ])('retains plugin annotation alias %s', (token, expected) => {
    expect(formatToExcelFormat(token)).toBe(expected);
  });

  it('uses the model currency and the existing unknown-token fallback', () => {
    expect(formatToExcelFormat('currency', 'USD')).toBe('$#,##0.00');
    for (const token of [null, undefined, '', 'unknown_format']) {
      expect(formatToExcelFormat(token)).toBe('#,##0.00');
    }
  });
});
