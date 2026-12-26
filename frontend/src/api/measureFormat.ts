import type { MeasureFormatSection, MeasureFormatToken } from "./types";
import { DEFAULT_CURRENCY, DISPLAY_LOCALE } from "./displayConfig";
import { parseExactDecimal, scaleExactDecimalText } from "../utils/exactDecimal";

export const MEASURE_FORMAT_TOKENS: MeasureFormatToken[] = [
  "currency",
  "percent",
  "percent_2dp",
  "integer",
  "decimal_2dp",
  "decimal_0",
  "decimal_1",
  "decimal_3",
  "decimal_4",
  "decimal_5",
  "decimal_6",
];

export function isMeasureFormatToken(value: string): value is MeasureFormatToken {
  return MEASURE_FORMAT_TOKENS.some((token) => token === value);
}

export const MEASURE_FORMAT_LABELS: Record<MeasureFormatToken, string> = {
  currency: "measureFormat.currency",
  percent: "measureFormat.percent",
  percent_2dp: "measureFormat.percent2dp",
  integer: "measureFormat.integer",
  decimal_2dp: "measureFormat.decimal2dp",
  decimal_0: "measureFormat.decimal0",
  decimal_1: "measureFormat.decimal1",
  decimal_3: "measureFormat.decimal3",
  decimal_4: "measureFormat.decimal4",
  decimal_5: "measureFormat.decimal5",
  decimal_6: "measureFormat.decimal6",
};

const DECIMAL_DP: Partial<Record<MeasureFormatToken, number>> = {
  decimal_0: 0,
  decimal_1: 1,
  decimal_2dp: 2,
  decimal_3: 3,
  decimal_4: 4,
  decimal_5: 5,
  decimal_6: 6,
};

function formatNumber(value: number | string, dp: number, group = true): string {
  return new Intl.NumberFormat(DISPLAY_LOCALE, {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
    useGrouping: group,
  }).format(value as number);
}

function formatCustom(value: number | string, sections: MeasureFormatSection[]): string {
  const exact = typeof value === "string" ? parseExactDecimal(value) : null;
  const sign = exact ? (exact.coefficient === 0n ? 0 : exact.coefficient < 0n ? -1 : 1) : Math.sign(Number(value));
  const index = sign === 0 && sections.length === 3 ? 2 : sign < 0 && sections.length >= 2 ? 1 : 0;
  const section = sections[index];
  if (section.decimal_places === null) return section.prefix;
  const magnitude = sign < 0 && index === 0
    ? value
    : (typeof value === "string" ? value.trim().replace(/^-/, "") : Math.abs(value));
  const percent = section.percent_suffix !== null;
  const shift = (percent ? 2 : 0) - 3 * section.scale;
  const scaled = shift ? scaleExactDecimalText(String(magnitude), shift)! : magnitude;
  const formatted = formatNumber(scaled, section.decimal_places, section.group_digits);
  const digits = section.show_leading_zero ? formatted : formatted.replace(/^(-?)0\./, "$1.");
  return section.prefix + digits + section.suffix + (percent ? "%" + section.percent_suffix : "");
}

/**
 * Format a measure value by its format token. `currency` is the model's
 * currency (`Model.display_currency`, ISO 4217); money values show its symbol.
 */
export function formatMeasureValue(
  value: unknown,
  token: string | null | undefined,
  currency?: string | null,
  sections?: MeasureFormatSection[] | null,
): string {
  if (value === null || value === undefined || value === "") {
    return "";
  }
  const exact = typeof value === "string" && parseExactDecimal(value) ? value : null;
  const num = typeof value === "number" ? value : Number(value);
  if (!exact && !Number.isFinite(num)) {
    return String(value);
  }
  if (!token) {
    return String(value);
  }
  if (sections?.length) {
    return formatCustom(exact ?? num, sections);
  }

  switch (token) {
    case "currency":
      return new Intl.NumberFormat(DISPLAY_LOCALE, {
        style: "currency",
        currency: currency || DEFAULT_CURRENCY,
      }).format((exact ?? num) as number);
    // F-015-07: the `percent` token's declared convention (matching the
    // canonical KPI formatter, model-service kpi_formatter.py:128-130) is
    // "value is a decimal ratio — multiply by 100". The old magnitude
    // heuristic (× 100 only when |num| < 1) flipped meaning at 1.0: a 101%
    // ratio (1.01) rendered as "1%" and yoy_growth_pct of +150% (1.5)
    // rendered as "2%". Always scale ratios; never branch on magnitude.
    case "percent":
      return `${formatNumber(exact ? scaleExactDecimalText(exact, 2)! : num * 100, 0)}%`;
    case "percent_2dp":
      return `${formatNumber(exact ? scaleExactDecimalText(exact, 2)! : num * 100, 2)}%`;
    case "integer":
      return formatNumber(exact ?? num, 0);
    default: {
      const dp = isMeasureFormatToken(token) ? DECIMAL_DP[token] : undefined;
      if (dp === undefined) {
        return String(value);
      }
      return formatNumber(exact ?? num, dp);
    }
  }
}
