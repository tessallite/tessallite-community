/** Exact arithmetic for NUMERIC values carried as JSON strings by /execute. */
export type ExactDecimal = { coefficient: bigint; scale: number };

const DECIMAL = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/;

export function parseExactDecimal(value: string): ExactDecimal | null {
  const match = DECIMAL.exec(value.trim());
  if (!match) return null;
  const exponent = match[5] ? Number(match[5]) : 0;
  if (!Number.isSafeInteger(exponent)) return null;
  const fractional = match[3] ?? match[4] ?? "";
  const digits = `${match[2] ?? ""}${fractional}`;
  const coefficient = BigInt(digits) * (match[1] === "-" ? -1n : 1n);
  return { coefficient, scale: fractional.length - exponent };
}

export function addExactDecimal(a: ExactDecimal, b: ExactDecimal): ExactDecimal {
  const scale = Math.max(a.scale, b.scale);
  return {
    coefficient: a.coefficient * 10n ** BigInt(scale - a.scale)
      + b.coefficient * 10n ** BigInt(scale - b.scale),
    scale,
  };
}

export function compareExactDecimal(a: ExactDecimal, b: ExactDecimal): number {
  // A typed threshold can have a large exponent. Compare magnitudes first so
  // alignment never builds a power of ten larger than the input digits require.
  if (a.scale !== b.scale) {
    const signA = a.coefficient < 0n ? -1 : a.coefficient > 0n ? 1 : 0;
    const signB = b.coefficient < 0n ? -1 : b.coefficient > 0n ? 1 : 0;
    if (signA !== signB) return signA < signB ? -1 : 1;
    if (!signA) return 0;
    const digitsA = a.coefficient.toString().length - a.scale;
    const digitsB = b.coefficient.toString().length - b.scale;
    if (digitsA !== digitsB) return digitsA < digitsB ? -signA : signA;
  }
  const scale = Math.max(a.scale, b.scale);
  const left = a.coefficient * 10n ** BigInt(scale - a.scale);
  const right = b.coefficient * 10n ** BigInt(scale - b.scale);
  return left < right ? -1 : left > right ? 1 : 0;
}

/**
 * Where ``value`` lies between ``low`` and ``high``, as a fraction from 0 to 1.
 * The differences are exact; only the final fraction is a double. An empty
 * range (``high`` not above ``low``) places every value at 0.
 */
export function exactDecimalProportion(value: ExactDecimal, low: ExactDecimal, high: ExactDecimal): number {
  const scale = Math.max(value.scale, low.scale, high.scale);
  const aligned = (x: ExactDecimal) => x.coefficient * 10n ** BigInt(scale - x.scale);
  const span = aligned(high) - aligned(low);
  const offset = aligned(value) - aligned(low);
  if (span <= 0n || offset <= 0n) return 0;
  if (offset >= span) return 1;
  const steps = 1_000_000n;
  return Number((offset * steps) / span) / Number(steps);
}

export function exactDecimalText(value: ExactDecimal): string {
  const { coefficient, scale } = value;
  if (coefficient === 0n) return "0";
  const sign = coefficient < 0n ? "-" : "";
  const digits = (coefficient < 0n ? -coefficient : coefficient).toString();
  if (scale <= 0) return sign + digits + "0".repeat(-scale);
  const padded = digits.padStart(scale + 1, "0");
  const decimal = `${padded.slice(0, -scale)}.${padded.slice(-scale)}`;
  return sign + decimal.replace(/\.?0+$/, "");
}

export function scaleExactDecimalText(value: string, places: number): string | null {
  const parsed = parseExactDecimal(value);
  return parsed ? exactDecimalText({ ...parsed, scale: parsed.scale - places }) : null;
}

/** Use a JSON number only when its serialized decimal preserves every digit. */
export function decimalForJson(text: string): number | string {
  const value = Number(text);
  if (!Number.isFinite(value)) return text;
  const exact = parseExactDecimal(text);
  if (!exact) return text;
  if (value === 0) return exact.coefficient === 0n ? value : text;
  const roundTrip = parseExactDecimal(String(value));
  return roundTrip && compareExactDecimal(exact, roundTrip) === 0 ? value : text;
}
