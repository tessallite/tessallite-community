import { measureFormatToExcel } from '@tessallite/shared-ui/utils/excelNumberFormat';
import aliases from './excelFormatAliases.json';

/** Older plugin annotations also carry date/time and legacy display aliases. */
export function formatToExcelFormat(token: string | null | undefined, currency?: string | null): string {
  if (token && Object.prototype.hasOwnProperty.call(aliases, token)) {
    return aliases[token as keyof typeof aliases];
  }
  return measureFormatToExcel(token, currency);
}

/** Whether a numeric quantity needs a replacement for this worksheet format. */
export function needsNumericFormat(format: string | undefined): boolean {
  if (!format) return false;
  if (format === '@') return true;
  // Quoted and escaped literals, padding, colors, conditions and currencies
  // can contain date letters. Elapsed-time and system date/time codes count.
  const codes = format.replace(/"[^"]*"|[\\_*].|\[([^\]]*)\]/g, (_, bracket?: string) =>
    bracket && /^(?:hh?|mm?|ss?|\$-(?:f400|f800|x-sysdate|x-systime))$/i.test(bracket) ? 'h' : '',
  );
  return /[ymdhs]|am\/pm|a\/p/i.test(codes);
}
