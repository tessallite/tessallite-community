import { useState } from "react";
import type { SystemSettingItem } from "../../api/client";

/**
 * The editable state of one setting row and its reconciliation with the
 * saved value the server returns.
 *
 * A draft is anchored to the saved value it was taken from (its baseline).
 * When a refresh brings a different saved value:
 * - an untouched draft, or one that already shows the new value, follows it;
 * - an edited draft is kept, and the row reports a conflict that the
 *   administrator resolves (use the saved value, or keep the edit against the
 *   new baseline) before Save is enabled.
 * Without this, an untouched control would keep showing a superseded value
 * and look edited, and saving it would restore the superseded policy.
 */

export type ControlName =
  | "switch"
  | "select"
  | "select-multi"
  | "cron"
  | "slider"
  | "number"
  | "hour-of-day"
  | "dict"
  | "url"
  | "text";

export type SettingDraft = {
  text: string;
  bool: boolean;
  selectValue: string;
  numericValue: number;
  list: string[];
};

export function resolveControl(item: SystemSettingItem): ControlName {
  if (item.ui_control) {
    return item.ui_control as ControlName;
  }
  // No automatic inference for hour-of-day — must be declared via ui_control.
  if (item.type === "bool") return "switch";
  if (item.type === "cron") return "cron";
  if (item.type === "int" || item.type === "float") return "number";
  if (item.type === "dict") return "dict";
  if (item.type === "list[str]") return "select-multi";
  return "text";
}

export function useSettingDraft(item: SystemSettingItem, control: ControlName) {
  const [baseline, setBaseline] = useState<unknown>(item.value);
  const [draft, setDraft] = useState<SettingDraft>(() => draftFrom(item, item.value));
  const [error, setError] = useState<string | null>(null);

  const dirty = !draftShows(control, item, draft, baseline);
  const savedValueMoved = !sameValue(item.value, baseline);
  const followsSavedValue = !dirty || draftMatches(control, item, draft, item.value);
  if (savedValueMoved && followsSavedValue) {
    // Adjusting state while rendering: React re-renders before committing.
    setBaseline(item.value);
    setDraft(draftFrom(item, item.value));
    setError(null);
  }

  return {
    draft,
    dirty,
    conflict: savedValueMoved && !followsSavedValue,
    error,
    setError,
    update: (patch: Partial<SettingDraft>) => {
      setDraft((current) => ({ ...current, ...patch }));
    },
    resetToDefault: () => {
      setDraft({
        ...draftFrom(item, item.default),
        numericValue: typeof item.default === "number" ? item.default : 0,
      });
      setError(null);
    },
    takeSavedValue: () => {
      setBaseline(item.value);
      setDraft(draftFrom(item, item.value));
      setError(null);
    },
    keepEdit: () => setBaseline(item.value),
  };
}

function draftFrom(item: SystemSettingItem, value: unknown): SettingDraft {
  return {
    text: stringify(value),
    bool: Boolean(value),
    selectValue: value === null || value === undefined ? "" : String(value),
    numericValue: typeof value === "number" ? value : Number(item.default ?? 0),
    list: Array.isArray(value) ? value.map(String) : [],
  };
}

/** True when the active control shows exactly ``value``. */
function draftShows(
  control: ControlName,
  item: SystemSettingItem,
  draft: SettingDraft,
  value: unknown,
): boolean {
  const shown = draftFrom(item, value);
  switch (control) {
    case "switch":
      return draft.bool === shown.bool;
    case "select":
    case "hour-of-day":
      return draft.selectValue === shown.selectValue;
    case "select-multi":
      return arraysEqual(draft.list, shown.list);
    case "slider":
      return typeof value !== "number" || draft.numericValue === value;
    default:
      return draft.text === shown.text;
  }
}

/** True when the draft shows ``value`` or would save exactly ``value``. */
function draftMatches(
  control: ControlName,
  item: SystemSettingItem,
  draft: SettingDraft,
  value: unknown,
): boolean {
  if (draftShows(control, item, draft, value)) return true;
  try {
    return sameValue(buildValue(item, control, draft), value);
  } catch {
    return false;
  }
}

// ---------------------------------------------------------------------------
// Parsing / formatting
// ---------------------------------------------------------------------------

export function buildValue(item: SystemSettingItem, control: ControlName, draft: SettingDraft): unknown {
  const { text, bool, selectValue, list, numericValue } = draft;
  switch (control) {
    case "switch":
      return bool;
    case "select":
      if (!selectValue) throw new Error("value is required");
      return selectValue;
    case "select-multi":
      return list;
    case "slider":
      return clampRatio(numericValue);
    case "hour-of-day":
      return Number(selectValue);
    case "number":
      return parseScalar(item.type, text);
    case "dict":
      try {
        return JSON.parse(text);
      } catch {
        throw new Error("invalid JSON");
      }
    default:
      // A text setting whose default is blank can be saved blank again.
      if (item.type === "str" && item.default === "" && !text.trim()) return "";
      return parseScalar(item.type, text);
  }
}

function parseScalar(type: string, raw: string): unknown {
  const trimmed = raw.trim();
  if (trimmed === "") throw new Error("value is required");
  if (type === "int") {
    const n = Number(trimmed);
    if (!Number.isFinite(n) || !Number.isInteger(n)) {
      throw new Error("must be an integer");
    }
    return n;
  }
  if (type === "float") {
    const n = Number(trimmed);
    if (!Number.isFinite(n)) throw new Error("must be a number");
    return n;
  }
  if (type === "list[str]") {
    return trimmed
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }
  return raw;
}

export function stringify(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value, null, 2);
  return String(value);
}

function sameValue(a: unknown, b: unknown): boolean {
  return canonical(a) === canonical(b);
}

function canonical(value: unknown): string {
  const text: string | undefined = JSON.stringify(value, (_key, part: unknown) =>
    part && typeof part === "object" && !Array.isArray(part)
      ? Object.fromEntries(
          Object.entries(part as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)),
        )
      : part,
  );
  return text === undefined ? "undefined" : text;
}

function arraysEqual(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const sa = [...a].sort();
  const sb = [...b].sort();
  return sa.every((v, i) => v === sb[i]);
}

export function clampRatio(v: number): number {
  if (!Number.isFinite(v)) return 0;
  if (v < 0) return 0;
  if (v > 1) return 1;
  return v;
}
