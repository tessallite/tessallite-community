/** Exact decimal arithmetic for authored KPI boundaries, before JSON transport. */
type DecimalParts = { coefficient: bigint; scale: number };

function parts(value: number | string): DecimalParts | null {
  const match = /^([+-]?)(\d+(?:\.\d*)?|\.\d+)(?:e([+-]?\d+))?$/i.exec(String(value).trim());
  if (!match) return null;
  const exponent = Number(match[3] ?? 0);
  if (!Number.isSafeInteger(exponent) || Math.abs(exponent) > 131072) return null;
  const [whole, fraction = ""] = match[2].split(".");
  return { coefficient: BigInt(`${match[1]}${whole}${fraction}`), scale: fraction.length - exponent };
}

function render({ coefficient, scale }: DecimalParts): string {
  if (coefficient === 0n) return "0";
  const sign = coefficient < 0n ? "-" : "";
  let digits = (coefficient < 0n ? -coefficient : coefficient).toString();
  if (scale <= 0) return sign + digits + "0".repeat(-scale);
  digits = digits.padStart(scale + 1, "0");
  return (sign + digits.slice(0, -scale) + "." + digits.slice(-scale)).replace(/\.?0+$/, "");
}

function transport(result: DecimalParts): number | string {
  const exact = render(result);
  const approximate = Number(exact);
  const roundtrip = parts(approximate);
  return Number.isFinite(approximate) && roundtrip && render(roundtrip) === exact ? approximate : exact;
}

/** The scale used by default absolute bands: |target|, or one for empty/zero. */
export function kpiTargetScale(target: number | string | null | undefined): number | string {
  const parsed = target == null ? null : parts(target);
  if (!parsed || parsed.coefficient === 0n) return 1;
  return render({ ...parsed, coefficient: parsed.coefficient < 0n ? -parsed.coefficient : parsed.coefficient });
}

export function multiplyKpiDecimal(value: number | string, factor: number | string): number | string {
  const a = parts(value);
  const b = parts(factor);
  if (!a || !b) return String(value);
  return transport({ coefficient: a.coefficient * b.coefficient, scale: a.scale + b.scale });
}

export function displayKpiBandBoundary(value: number | string, percentOfTarget: boolean): number | string {
  return percentOfTarget ? multiplyKpiDecimal(value, 100) : value;
}

export function addKpiDecimal(value: number | string, increment: number): number | string {
  const a = parts(value);
  const b = parts(increment);
  if (!a || !b) return String(value);
  const scale = Math.max(a.scale, b.scale);
  return transport({ coefficient: a.coefficient * 10n ** BigInt(scale - a.scale)
    + b.coefficient * 10n ** BigInt(scale - b.scale), scale });
}
