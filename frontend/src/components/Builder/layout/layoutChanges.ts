import type { CanvasLayout, CanvasLayoutChanges } from "../../../api/types";

/**
 * What one canvas layout save sends: only the entries the canvas changed since
 * the layout the server last held for it, never the whole layout. A save then
 * cannot replace a position, route or note that another write stored after the
 * canvas loaded, such as a version revert. The model service applies the
 * change set to the stored layout (`src/api/_canvas_layout.py`), and the draft
 * revision the save carries refuses it when the model changed elsewhere.
 *
 * `tables` and `edges` are compared entry by entry; every other key whole. A
 * removed entry or key is sent as null.
 */
const ENTRY_MAPS = new Set(["tables", "edges"]);

type Json = unknown;

function sameValue(a: Json, b: Json): boolean {
  if (a === b) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) &&
      a.length === b.length && a.every((value, index) => sameValue(value, b[index]));
  }
  const left = a as Record<string, Json>;
  const right = b as Record<string, Json>;
  // Key order is not meaning: the server's JSON store reorders keys.
  for (const key of new Set([...Object.keys(left), ...Object.keys(right)])) {
    if (!sameValue(left[key], right[key])) return false;
  }
  return true;
}

function entriesOf(value: Json): Record<string, Json> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, Json>)
    : {};
}

/** The change set from `saved` to `current`, or null when nothing changed. */
export function canvasLayoutChanges(
  saved: CanvasLayout,
  current: CanvasLayout,
): CanvasLayoutChanges | null {
  const before = saved as Record<string, Json>;
  const after = current as Record<string, Json>;
  const changes: Record<string, Json> = {};
  for (const key of new Set([...Object.keys(before), ...Object.keys(after)])) {
    if (ENTRY_MAPS.has(key)) {
      const savedEntries = entriesOf(before[key]);
      const currentEntries = entriesOf(after[key]);
      const changed: Record<string, Json> = {};
      for (const id of new Set([...Object.keys(savedEntries), ...Object.keys(currentEntries)])) {
        if (!sameValue(savedEntries[id], currentEntries[id])) changed[id] = currentEntries[id] ?? null;
      }
      if (Object.keys(changed).length) changes[key] = changed;
    } else if (!sameValue(before[key], after[key])) {
      changes[key] = after[key] ?? null;
    }
  }
  return Object.keys(changes).length ? (changes as CanvasLayoutChanges) : null;
}
