/**
 * Excel number format for money amounts in a model's currency (Bug-7189 /
 * Bug-6660). Shared by the web app's XLSX export and the Excel add-in's table
 * insert, so both write the same format as the XMLA gateway's FORMAT_STRING
 * (shared/schemas/locale_codes.py `currency_format_string`, same rule):
 *
 *   - USD keeps the classic `$#,##0.00`;
 *   - any other currency puts its symbol in quotes before the number, with a
 *     space after a letter symbol: `"€"#,##0.00`, `"CHF "#,##0.00`, `"¥"#,##0`.
 *
 * The symbol and decimals are the ones the web grid shows (en-US
 * Intl.NumberFormat). An unknown or empty code falls back to USD.
 */
export const DEFAULT_CURRENCY = "USD";

export function excelCurrencyFormat(code?: string | null): string {
  let formatter: Intl.NumberFormat;
  try {
    formatter = new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: (code || DEFAULT_CURRENCY).toUpperCase(),
    });
  } catch {
    formatter = new Intl.NumberFormat("en-US", { style: "currency", currency: DEFAULT_CURRENCY });
  }
  let symbol = formatter.formatToParts(0).find((p) => p.type === "currency")?.value ?? "$";
  const decimals = formatter.resolvedOptions().maximumFractionDigits ?? 2;
  const number = "#,##0" + (decimals > 0 ? "." + "0".repeat(decimals) : "");
  if (symbol === "$") return "$" + number;
  if (/\p{L}$/u.test(symbol)) symbol += " ";
  return `"${symbol}"${number}`;
}
