import type { Measure } from "../../../../api/types";

export function resolveReferencedMeasures(
  names: readonly string[],
  allMeasures: Measure[],
): { resolved: Measure[]; unresolvedNames: string[] } {
  const byName = new Map(allMeasures.map((x) => [x.name, x]));
  const resolved: Measure[] = [];
  const unresolvedNames: string[] = [];
  for (const n of names) {
    const m = byName.get(n);
    if (m) resolved.push(m);
    else unresolvedNames.push(n);
  }
  return { resolved, unresolvedNames };
}
