import { ExactNumber } from "../../api/personaJson";
import type { Dimension } from "../../api/types";

/** Summarize the mandatory filters using the canvas dimension labels. */
export function summarizeDefaultFilters(
  defaultFilters: Record<string, unknown> | null | undefined,
  dimensions: readonly Pick<Dimension, "id" | "name" | "display_name">[],
): string[] {
  if (!defaultFilters) return [];
  const names = new Map(dimensions.map((dimension) => [
    dimension.id, dimension.display_name || dimension.name,
  ]));
  const out: string[] = [];
  for (const [key, raw] of Object.entries(defaultFilters)) {
    if (key.startsWith("@")) continue;
    const dim = names.get(key) ?? key;
    if (Array.isArray(raw)) {
      out.push(`${dim} in [${raw.join(', ')}]`);
    } else if (raw != null && typeof raw === 'object' && !(raw instanceof ExactNumber)) {
      const [op, val] = Object.entries(raw as Record<string, unknown>)[0] ?? [];
      if (op !== undefined) out.push(`${dim} ${op} ${String(val)}`);
    } else {
      out.push(`${dim} = ${String(raw)}`);
    }
  }
  return out;
}
