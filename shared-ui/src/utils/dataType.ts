/**
 * "Is this a date or timestamp type" for the web app. Mirror of
 * `tessallite/shared/connector_qualify.py` (`normalize_type_token` and the date
 * and timestamp token sets, asked there through `is_date_anchor_type`); both
 * run the truth table `tessallite/shared/schemas/date_type_cases.json`.
 *
 * Ask through `isDateAnchorType`; never test a type name by substring. A
 * source type that should count and does not is added to the token sets in
 * both files and to the table, once.
 */
const DATE_TYPES: ReadonlySet<string> = new Set(["DATE"]);
const TIMESTAMP_TYPES: ReadonlySet<string> = new Set([
  "TIMESTAMP",
  "TIMESTAMPTZ",
  "TIMESTAMP_TZ",
  "TIMESTAMP_LTZ",
  "TIMESTAMPLTZ",
  "TIMESTAMP_NTZ",
  "TIMESTAMPNTZ",
  "DATETIME",
  "DATETIME2",
  "SMALLDATETIME",
  "DATETIMEOFFSET",
]);

/**
 * The canonical leading token of a source type: upper case, without the
 * precision in parentheses, first word only ("timestamp without time zone"
 * and "TIMESTAMP(3)" both give "TIMESTAMP").
 */
export function normalizeTypeToken(dataType: string | null | undefined): string {
  const [head = ""] = (dataType ?? "").toUpperCase().split("(", 1);
  const [token = ""] = head.trim().split(/\s+/, 1);
  return token;
}

/** A calendar date or a date with a time of day. A pure time of day is not. */
export function isDateAnchorType(dataType: string | null | undefined): boolean {
  const token = normalizeTypeToken(dataType);
  return DATE_TYPES.has(token) || TIMESTAMP_TYPES.has(token);
}

/** A date with a time of day. */
export function isTimestampType(dataType: string | null | undefined): boolean {
  return TIMESTAMP_TYPES.has(normalizeTypeToken(dataType));
}

export const DATE_TYPE_TOKENS: readonly string[] = [...DATE_TYPES];
export const TIMESTAMP_TYPE_TOKENS: readonly string[] = [...TIMESTAMP_TYPES];

// Match shared/connector_qualify.py INTEGER_TYPE_TOKENS.
const INTEGER_TYPE_TOKENS = new Set([
  'INT', 'INTEGER', 'SMALLINT', 'BIGINT', 'TINYINT', 'INT2', 'INT4', 'INT8', 'LONG', 'INT64',
]);

export function isIntegerType(type: string | null | undefined): boolean {
  return Boolean(type && !type.trim().endsWith("[]") && INTEGER_TYPE_TOKENS.has(normalizeTypeToken(type)));
}

const NUMERIC_TYPE_TOKENS = new Set([
  ...INTEGER_TYPE_TOKENS, 'MEDIUMINT', 'INT16', 'INT32', 'UINT16', 'UINT32', 'UINT64',
  'DEC', 'DECIMAL', 'NUMERIC', 'NUMBER', 'BIGNUMERIC', 'BIGDECIMAL',
  'FLOAT', 'FLOAT4', 'FLOAT8', 'FLOAT32', 'FLOAT64', 'DOUBLE', 'REAL',
  'MONEY', 'SMALLMONEY', 'SERIAL', 'SMALLSERIAL', 'BIGSERIAL', 'SERIAL2', 'SERIAL4', 'SERIAL8',
]);

export function isNumericType(type: string | undefined): boolean {
  return Boolean(type && !type.trim().endsWith("[]") && NUMERIC_TYPE_TOKENS.has(normalizeTypeToken(type)));
}

const BOOLEAN_TYPE_TOKENS = new Set(["BOOLEAN", "BOOL"]);

/** A true/false column. SQL Server BIT is a number and is not included. */
export function isBooleanType(type: string | null | undefined): boolean {
  return Boolean(type && !type.trim().endsWith("[]") && BOOLEAN_TYPE_TOKENS.has(normalizeTypeToken(type)));
}

const NUMERIC_TEXT = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;

/**
 * Text whose leading zeros carry meaning: a product code, a cost centre, a
 * zip code, an account number. `Number('0042')` is 42, and a measure column
 * holding `'0042'` would silently become the wrong value in a cell. A real
 * `Decimal` never serialises with a leading zero before another digit, so
 * refusing this shape costs the shim nothing.
 */
const SIGNIFICANT_LEADING_ZERO = /^[+-]?0\d/;

/** Validate the spelling of a decimal independently of JavaScript's range. */
export function decimalText(value: string): string | null {
  const text = value.trim();
  return NUMERIC_TEXT.test(text) && !SIGNIFICANT_LEADING_ZERO.test(text) ? text : null;
}
