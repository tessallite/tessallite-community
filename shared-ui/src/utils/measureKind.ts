/**
 * The three independent properties of a measure, for the web app and the
 * Excel add-in. Mirror of `tessallite/shared/schemas/measure_kinds.py`; both
 * run the truth table `tessallite/shared/schemas/measure_kinds_cases.json`.
 *
 *   - Backing: physical (reads a source column) or user-defined attribute.
 *     Held by `user_defined_attribute_id`.
 *   - Time: standard or time variant. Held by `variant_kind` together with
 *     its base-measure reference `variant_of_measure_id`.
 *   - Derivation: plain, calculated or composite. Held by `measure_type`.
 *
 * The stored token "standard" means only "not calculated and not composite".
 * Ask each question through these functions; never compare the token to
 * decide a different property.
 */
export const DERIVATION_PLAIN = "standard";
export const DERIVATION_CALCULATED = "calculated";
export const DERIVATION_COMPOSITE = "composite";

/** The declared values of the stored `measure_type`. */
export type MeasureType =
  | typeof DERIVATION_PLAIN
  | typeof DERIVATION_CALCULATED
  | typeof DERIVATION_COMPOSITE;

export const MEASURE_TYPES: readonly MeasureType[] = [
  DERIVATION_PLAIN,
  DERIVATION_CALCULATED,
  DERIVATION_COMPOSITE,
];

export interface MeasureKindFields {
  measure_type?: string | null;
  user_defined_attribute_id?: string | null;
  variant_kind?: string | null;
  variant_of_measure_id?: string | null;
}

function token(measure: MeasureKindFields): string {
  return (measure.measure_type ?? "").trim().toLowerCase();
}

/** Derivation: an expression over other measures. */
export function isCalculatedMeasure(measure: MeasureKindFields): boolean {
  return token(measure) === DERIVATION_CALCULATED;
}

/** Derivation: composed from measures of several models. */
export function isCompositeMeasure(measure: MeasureKindFields): boolean {
  return token(measure) === DERIVATION_COMPOSITE;
}

/** Derivation: calculated or composite, that is, not plain. */
export function isDerivedMeasure(measure: MeasureKindFields): boolean {
  return isCalculatedMeasure(measure) || isCompositeMeasure(measure);
}

/** Backing: the measure reads a user-defined attribute. */
export function isUdaBackedMeasure(measure: MeasureKindFields): boolean {
  return measure.user_defined_attribute_id != null;
}

/** Time: the measure is a time variant of a base measure. */
export function isTimeVariantMeasure(measure: MeasureKindFields): boolean {
  return measure.variant_kind != null || measure.variant_of_measure_id != null;
}

/** Plain, not attribute-backed and not a time variant, all three at once. */
export function isPlainPhysicalStandardMeasure(
  measure: MeasureKindFields,
): boolean {
  return !(
    isDerivedMeasure(measure) ||
    isUdaBackedMeasure(measure) ||
    isTimeVariantMeasure(measure)
  );
}
