import type { Measure } from '../../types/tessallite';

export interface MeasureLibraryEntry {
  measure: Measure;
  variants: Measure[];
}

/**
 * Group time-variant measures under their base measure.
 *
 * Search hits are `hits` (already matched on name, description, glossary).
 * A hit on a variant still shows that variant, nested under its base even
 * when the base name itself did not match. A hit on the base shows every
 * variant under it. A variant whose base is not in the catalogue stays a
 * top-level card.
 */
export function layoutMeasureLibrary(
  catalog: Measure[],
  hits: Measure[],
): MeasureLibraryEntry[] {
  const hitIds = new Set(hits.map((measure) => measure.id));
  const byId = new Map(catalog.map((measure) => [measure.id, measure]));
  const unfiltered = catalog.length === hitIds.size && catalog.every((measure) => hitIds.has(measure.id));
  const variantsOf = new Map<string, Measure[]>();

  for (const measure of catalog) {
    const baseId = measure.variant_of_measure_id;
    if (!baseId || baseId === measure.id || !byId.has(baseId)) continue;
    const list = variantsOf.get(baseId) ?? [];
    list.push(measure);
    variantsOf.set(baseId, list);
  }

  const variantIds = new Set<string>();
  for (const list of variantsOf.values()) {
    for (const variant of list) variantIds.add(variant.id);
  }

  const entries: MeasureLibraryEntry[] = [];
  const seen = new Set<string>();

  for (const measure of catalog) {
    if (variantIds.has(measure.id) || seen.has(measure.id)) continue;
    const variants = variantsOf.get(measure.id) ?? [];
    const baseHit = hitIds.has(measure.id);
    const matchingVariants = variants.filter((variant) => hitIds.has(variant.id));
    if (unfiltered) {
      entries.push({ measure, variants });
      seen.add(measure.id);
      continue;
    }
    if (baseHit) {
      entries.push({ measure, variants });
      seen.add(measure.id);
    } else if (matchingVariants.length > 0) {
      entries.push({ measure, variants: matchingVariants });
      seen.add(measure.id);
    }
  }

  for (const measure of hits) {
    if (seen.has(measure.id) || variantIds.has(measure.id)) continue;
    entries.push({ measure, variants: [] });
    seen.add(measure.id);
  }

  return entries;
}
