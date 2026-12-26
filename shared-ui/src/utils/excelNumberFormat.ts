import { excelCurrencyFormat } from "./currencyFormat";
import formats from "./excelNumberFormats.json";

/** Native formats change display only; spreadsheet cells keep the returned value. */
export function measureFormatToExcel(
  token: string | null | undefined,
  currency?: string | null,
): string {
  if (token === "currency") return excelCurrencyFormat(currency);
  if (token && Object.prototype.hasOwnProperty.call(formats, token)) {
    return formats[token as keyof typeof formats];
  }
  return formats.decimal_2dp;
}
