import { formatToExcelFormat } from './excelNumberFormat';

const ANCHOR_DATE = Date.UTC(2000, 0, 1);
const ANCHOR_1900 = 36526;
const MARCH_1900 = Date.UTC(1900, 2, 1);
const MS_PER_DAY = 86_400_000;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const ISO_TIMESTAMP = /^(\d{4}-\d{2}-\d{2})[T ](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/;

export type ExcelDateType = 'date' | 'timestamp' | 'zoned-timestamp';

/** Classify declared physical types. Calendar labels and SQL time-only types are separate. */
export function excelDateType(type: string | undefined): ExcelDateType | undefined {
  if (typeof type !== 'string') return undefined;
  const name = type.toLowerCase().replace(/\(\d+\)/, '').trim();
  if (name === 'date') return 'date';
  if (name && /^(?:timestamptz|datetimeoffset|timestamp_(?:ltz|tz)|timestamp with (?:local )?time zone)$/.test(name)) {
    return 'zoned-timestamp';
  }
  if (name && /^(?:datetime2?|smalldatetime|timestamp(?:_ntz| without time zone)?)$/.test(name)) {
    return 'timestamp';
  }
}

/** Use the host's DATE evaluation to respect both workbook date systems. */
export function loadExcelDateAnchor(context: Excel.RequestContext): Excel.FunctionResult<number> | undefined {
  if (typeof Office !== 'undefined' && Office.context?.requirements?.isSetSupported('ExcelApi', '1.2') === false) {
    return undefined;
  }
  const anchor = context.workbook.functions.date(2000, 1, 1);
  anchor.load('value');
  return anchor;
}

/**
 * The active workbook's date anchor, or undefined when Excel cannot tell. Only
 * the pane can evaluate DATE in the workbook. Never infer the date system
 * inside a formula.
 */
export async function readWorkbookDateAnchor(): Promise<number | undefined> {
  if (typeof Excel === 'undefined') return undefined;
  return Excel.run(async context => {
    const date = loadExcelDateAnchor(context);
    if (!date) return undefined;
    await context.sync();
    return date.value;
  }).catch(() => undefined);
}

export function excelDateFormat(type: ExcelDateType): string {
  return type === 'date' ? formatToExcelFormat('date') : `${formatToExcelFormat('datetime')}.000`;
}

export function toExcelDateSerial(value: string, type: ExcelDateType, anchor: number): number | undefined {
  const timestamp = type === 'date' ? null : ISO_TIMESTAMP.exec(value);
  const date = timestamp ? timestamp[1] : value;
  if (!ISO_DATE.test(date)) return undefined;
  const midnight = Date.parse(date);
  if (!Number.isFinite(midnight) || new Date(midnight).toISOString().slice(0, 10) !== date) return undefined;
  // Keep sub-millisecond coordinates exact for drill-through.
  if (timestamp?.[2] && /[1-9]/.test(timestamp[2].slice(3))) return undefined;
  const ms = timestamp
    ? Date.parse(value.replace(' ', 'T') + (timestamp[3] ? '' : 'Z'))
    : midnight;
  const serial = anchor + (ms - ANCHOR_DATE) / MS_PER_DAY;
  // Excel's 1900 system includes a fictional leap day between serials 59 and 61.
  const adjusted = anchor === ANCHOR_1900 && ms < MARCH_1900 ? serial - 1 : serial;
  if (!Number.isFinite(adjusted) || adjusted < (anchor === ANCHOR_1900 ? 1 : 0)
    || ms >= Date.UTC(10000, 0, 1)) return undefined;
  return adjusted;
}

/** A date cell on the clipboard. Excel reads its text as a date of the workbook that receives it. */
export class ExcelDateText {
  constructor(readonly text: string, readonly format: string) {}

  toString(): string {
    return this.text;
  }
}

/** The clipboard form of a value that toExcelDateSerial can insert; undefined keeps the value as text. */
export function excelDateText(value: unknown, type: ExcelDateType | undefined): ExcelDateText | undefined {
  if (!type || typeof value !== 'string') return undefined;
  const serial = toExcelDateSerial(value, type, ANCHOR_1900);
  if (serial === undefined) return undefined;
  const text = fromExcelDateSerial(serial, type === 'date' ? 'date' : 'timestamp', ANCHOR_1900);
  // The decimal mark of a fraction depends on the reader's locale, so such a time stays text.
  if (!text || (type !== 'date' && !text.endsWith('.000'))) return undefined;
  return new ExcelDateText(text.replace('T', ' ').replace(/\.000$/, ''), excelDateFormat(type));
}

/** Convert a native workbook value back to a governed drill coordinate. */
export function fromExcelDateSerial(value: number, type: ExcelDateType, anchor: number): string | undefined {
  if (!Number.isFinite(value) || value < (anchor === ANCHOR_1900 ? 1 : 0)) return undefined;
  if (anchor === ANCHOR_1900 && Math.floor(value) === 60) return undefined;
  const adjusted = anchor === ANCHOR_1900 && value < 60 ? value + 1 : value;
  const ms = Math.round((adjusted - anchor) * MS_PER_DAY) + ANCHOR_DATE;
  if (!Number.isFinite(ms) || ms >= Date.UTC(10000, 0, 1)) return undefined;
  const iso = new Date(ms).toISOString();
  if (type === 'date') return iso.slice(0, 10);
  return type === 'zoned-timestamp' ? iso : iso.slice(0, -1);
}
