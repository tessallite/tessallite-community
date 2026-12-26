import { decimalText } from "./dataType";

// Spreadsheet importers can trim leading whitespace and treat full-width
// formula characters as their ASCII equivalents.
const FORMULA_START = /^(?:[\t\r\n]|\s*[=+@\-＝＋－＠])/u;

export function isFormulaLikeText(cell: string): boolean {
  return FORMULA_START.test(cell);
}

/** Keep source text literal when a spreadsheet would interpret it as a formula. */
export function escapeLiteralString(cell: string): string {
  return isFormulaLikeText(cell) ? `'${cell}` : cell;
}

/** Reserve the apostrophe prefix without merging captions that already start with one. */
export function escapeTsvText(text: string, literal = false): string {
  if (literal || text.startsWith("'")) return `'${text}`;
  return escapeLiteralString(text);
}

/** A plain-text paste may consume a leading text qualifier. */
export function escapePlainClipboardText(text: string, literal = false): string {
  return escapeTsvText(text, literal || isFormulaLikeText(text.replace(/^[\s"]+/, "")));
}

class LiteralMemberCaption {
  constructor(readonly text: string) {}

  toString(): string {
    return this.text;
  }
}

/** Convert a decimal to an Excel number when its precision and range allow it. */
export function excelDecimalNumber(value: string, { allowRounding = false } = {}): number | undefined {
  const decimal = decimalText(value);
  if (decimal === null) return undefined;

  const [mantissa = ""] = decimal.split(/[eE]/, 1);
  const significantDigits = mantissa.replace(/[+.-]/g, "").replace(/^0+|0+$/g, "");
  if (!allowRounding && significantDigits.length > 15) return undefined;
  if (significantDigits.length === 0) return 0;

  const number = Number(decimal);
  const magnitude = Math.abs(number);
  // Excel worksheet cells do not support subnormal numbers.
  if (magnitude >= 2.2250738585072014e-308 && magnitude <= 9.99999999999999e307) return number;
}

export function tableCellValue<T>(
  row: Record<string, T> | undefined,
  column: string,
): T | undefined {
  return row && Object.prototype.hasOwnProperty.call(row, column) ? row[column] : undefined;
}

/** Project governed table rows to spreadsheet values without changing the source rows. */
export function spreadsheetMemberRows(
  rows: Record<string, unknown>[],
  labels?: (Record<string, string> | undefined)[],
  decimalColumns?: ReadonlySet<string>,
): Record<string, unknown>[] {
  if (labels?.length !== rows.length) return rows;
  const memberColumns = new Set(labels.flatMap((row) => Object.keys(row ?? {})));
  if (memberColumns.size === 0) return rows;

  // JSON can represent typed members such as -2 and -2.0 as the same number.
  // Keep one native cell per value and preserve any other distinct caption as text.
  const nativeCaptions = new Map<string, Map<number, string>>();
  const nativeNumber = (value: unknown, column: string) => {
    if (typeof value === "number") return value;
    if (typeof value === "string" && decimalColumns?.has(column)) return excelDecimalNumber(value);
  };
  for (const column of memberColumns) {
    const captions = new Map<number, string>();
    nativeCaptions.set(column, captions);
    rows.forEach((row, index) => {
      const value = tableCellValue(row, column);
      const number = nativeNumber(value, column);
      if (number === undefined) return;
      const canonical = String(number);
      const caption = tableCellValue(labels[index], column) ?? String(value);
      if (excelDecimalNumber(caption) !== number) return;
      const previous = captions.get(number);
      if (previous === undefined || caption === canonical || (previous !== canonical && caption < previous)) {
        captions.set(number, caption);
      }
    });
  }

  return rows.map((row, index) => {
    const exported = { ...row };
    for (const column of memberColumns) {
      const value = tableCellValue(row, column);
      const caption = tableCellValue(labels[index], column);
      const number = nativeNumber(value, column);
      const nativeCaption = number === undefined ? undefined : nativeCaptions.get(column)?.get(number);
      const text = caption ?? String(value);
      if (nativeCaption !== undefined) {
        if (text === nativeCaption) continue;
      } else if (caption === undefined || caption === (typeof value === "boolean" ? String(value) : value)) {
        continue;
      }
      // Exporters stringify literal labels without converting them as decimal strings.
      Object.defineProperty(exported, column, { value: new LiteralMemberCaption(text), enumerable: true });
    }
    return exported;
  });
}

const NUMBER_TEXT = /^[+\-−]?(?:\p{Sc}\s*)?(?:\p{Nd}+(?:[.,٫٬\p{Zs}'’]\p{Nd}+)*[.,٫]?|[.,٫]\p{Nd}+)(?:e[+\-−]?\p{Nd}+)?(?:\s*[%٪\p{Sc}])?$/iu;
const DATE_TEXT = /^(?:(?:\p{Nd}{1,2}[-/.\p{Zs}]){1,2}\p{Nd}{1,2}|\p{Nd}{4}(?:[-/.\p{Zs}]\p{Nd}{1,2}){1,2}|(?:\p{Nd}{1,2}[-/.\p{Zs}]){1,2}\p{Nd}{4})$/u;
const TIME_TEXT = /^(?:(\p{Nd}{1,4}[-/.]\p{Nd}{1,2}[-/.]\p{Nd}{1,4})[T ])?(\p{Nd}{1,2}):(\p{Nd}{2})(?::(\p{Nd}{2})(?:[.,](\p{Nd}+))?)?(?:(\s*[ap]\.?m\.?)|(z)|[+-](\p{Nd}{2}):?(\p{Nd}{2}))?$/iu;
const NAMED_DATE = /^(?:(\p{Nd}{1,4})[\p{Zs}./-]*)?([\p{L}\p{M}]+)\.?(?:[\p{Zs}./-]*(\p{Nd}{1,4}))?(?:[,\p{Zs}./-]+(\p{Nd}{1,4}))?$/u;

function decimalPartValue(part: string): number {
  if (/^[0-9]+$/.test(part)) return Number(part);
  let value = 0;
  for (const digit of part) {
    const point = digit.codePointAt(0)!;
    let zero = point;
    // Unicode decimal digits occur in ordered runs of ten, sometimes adjacent.
    while (/\p{Nd}/u.test(String.fromCodePoint(zero - 1))) zero--;
    value = value * 10 + (point - zero) % 10;
  }
  return value;
}

function spreadsheetYear(part: string): number | undefined {
  const year = decimalPartValue(part);
  if (/^\p{Nd}{1,2}$/u.test(part)) return year + (year < 30 ? 2000 : 1900);
  if (year >= 1900) return year;
}

function isCalendarDate(month: number, day: number, year = 2000): boolean {
  if (month < 1 || month > 12 || day < 1) return false;
  // Excel recognises its legacy leap day in the 1900 date system.
  const daysInMonth = month === 2 && year === 1900 ? 29 : new Date(Date.UTC(year, month, 0)).getUTCDate();
  return day <= daysInMonth;
}

function isNumericDate(text: string): boolean {
  // DATE_TEXT admits two or three parts.
  const parts = text.split(/[-/.\p{Zs}]/u);
  const [firstPart = "", secondPart = "", thirdPart = ""] = parts;
  const [first, second, third] = [firstPart, secondPart, thirdPart].map(decimalPartValue) as [number, number, number];
  const yearFirst = /^\p{Nd}{4}$/u.test(firstPart);
  const yearLast = /^\p{Nd}{4}$/u.test(thirdPart);
  if (parts.length === 2) {
    // A short pair can be a month/day or a month/two-digit year.
    return (first >= 1 && first <= 12 && spreadsheetYear(secondPart) !== undefined)
      || (second >= 1 && second <= 12 && spreadsheetYear(firstPart) !== undefined);
  }
  const leadingYear = spreadsheetYear(firstPart);
  const trailingYear = spreadsheetYear(thirdPart);
  return (!yearLast && leadingYear !== undefined && isCalendarDate(second, third, leadingYear))
    || (!yearFirst && trailingYear !== undefined
      && (isCalendarDate(first, second, trailingYear) || isCalendarDate(second, first, trailingYear)));
}

function isSpreadsheetTime(match: RegExpExecArray): boolean {
  const [, date, hour = "", minute = "", second = "0", fraction = "0", meridiem, utc, offsetHour, offsetMinute = ""] = match;
  // An unqualified time can be an elapsed spreadsheet value, e.g. 28:15.
  if (!date && !meridiem && !utc && !offsetHour) return true;

  const hours = decimalPartValue(hour);
  const minutes = decimalPartValue(minute);
  const seconds = decimalPartValue(second);
  if (meridiem && (hours < 1 || hours > 12)) return false;
  if (hours > 24 || minutes > 59 || seconds > 59) return false;
  // 24:00 is end-of-day midnight. A numeric offset still tops out at 23:59.
  if (hours === 24 && (minutes !== 0 || seconds !== 0 || decimalPartValue(fraction) !== 0)) return false;
  if (offsetHour && (decimalPartValue(offsetHour) > 23 || decimalPartValue(offsetMinute) > 59)) return false;
  return date === undefined || (DATE_TEXT.test(date) && isNumericDate(date));
}

let monthNames: ReadonlyMap<string, number> | undefined;

function namedMonth(word: string): number | undefined {
  monthNames ??= new Map([undefined, "en"].flatMap((locale) =>
    (["long", "short"] as const).flatMap((month) => {
      const format = new Intl.DateTimeFormat(locale, { calendar: "gregory", timeZone: "UTC", month, day: "numeric" });
      return Array.from({ length: 12 }, (_, index) => {
        const name = format.formatToParts(Date.UTC(2000, index, 1))
          .find((part) => part.type === "month")?.value.normalize("NFKC").toLowerCase().replace(/\.$/u, "") ?? "";
        return [name, index + 1] as const;
      });
    }),
  ));
  return monthNames.get(word.toLowerCase());
}

function isNamedDate(text: string): boolean {
  const match = NAMED_DATE.exec(text);
  if (!match) return false;
  const [, before, name = "", after, last] = match;
  const month = namedMonth(name);
  if (month === undefined || (before && after && last)) return false;

  const dayOrYear = before ?? after ?? last;
  if (!dayOrYear) return false;
  const other = before ? after ?? last : after && last;
  if (!other) return isCalendarDate(month, decimalPartValue(dayOrYear)) || spreadsheetYear(dayOrYear) !== undefined;

  const yearFirst = /^\p{Nd}{4}$/u.test(dayOrYear);
  const year = spreadsheetYear(yearFirst ? dayOrYear : other);
  return year !== undefined && isCalendarDate(month, decimalPartValue(yearFirst ? other : dayOrYear), year);
}

function mayConvertSpreadsheetText(value: string): boolean {
  const text = value.trim().normalize("NFKC");
  if (/^(?:true|false|#div\/0!)$/i.test(text)) return true;
  if (!/\p{Nd}/u.test(text)) return false;

  // Account for grouped/locale decimals, scientific notation, accounting
  // numbers, fractions, and date/time spellings without matching arbitrary IDs.
  const number = text.startsWith("(") && text.endsWith(")") ? text.slice(1, -1).trim() : text;
  if (DATE_TEXT.test(text)) {
    // A date-shaped number with a single dot can still be a decimal.
    return isNumericDate(text) || /^\p{Nd}+\.\p{Nd}+$/u.test(text);
  }
  if (NUMBER_TEXT.test(number)) return true;
  const time = TIME_TEXT.exec(text);
  if (time) return isSpreadsheetTime(time);
  if (/^\p{Nd}+\s+\p{Nd}+\/\p{Nd}+$/u.test(text)) return true;
  return isNamedDate(text);
}

/** Encode a spreadsheet field without rounding a governed decimal string. */
export function spreadsheetCellText(
  value: unknown,
  encodeText: (text: string, literal: boolean) => string,
  isNumeric = false,
): string {
  if (value == null) return "";
  if (value instanceof LiteralMemberCaption) return encodeText(value.text, true);
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  if (isNumeric && typeof value === "string") {
    const decimal = decimalText(value);
    if (decimal !== null) return decimal.replace(/^\+/, "");
  }
  const literal = typeof value === "string" && (
    isFormulaLikeText(value)
    || isFormulaLikeText(value.replace(/^[\s"']+/, ""))
    || mayConvertSpreadsheetText(value.replace(/^'+/, ""))
  );
  return encodeText(String(value), literal);
}

/** Quote a TSV field so embedded separators stay inside the cell. */
export function quoteTsvField(cell: string): string {
  return /["\t\r\n]/.test(cell) ? `"${cell.replace(/"/g, '""')}"` : cell;
}
