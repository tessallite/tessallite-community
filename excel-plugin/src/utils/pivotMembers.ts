import { toWorksheetValue, type WorksheetValue } from './dataTypes';

export interface PivotMemberLabels {
  nullLabel?: string;
  emptyLabel?: string;
}

/** Keep missing, null and empty members distinct and preserve tuple boundaries. */
export function pivotMemberKey(values: readonly unknown[]): string {
  return JSON.stringify(values.map(value => {
    if (value === undefined) return ['u'];
    if (value === null) return ['n'];
    if (typeof value === 'string') return ['s', value];
    if (typeof value === 'number') return ['d', value];
    if (typeof value === 'boolean') return ['b', value];
    return ['j', JSON.stringify(value)];
  }));
}

export function pivotMemberLabel(value: unknown, labels?: PivotMemberLabels): string {
  if (value == null) return labels?.nullLabel ?? '';
  if (value === '') return labels?.emptyLabel ?? '';
  return String(toWorksheetValue(value));
}

function hasReservedCaption(cell: string, labels: PivotMemberLabels): boolean {
  const unescaped = cell.replace(/^\\+/, '').toLowerCase();
  return [labels.nullLabel, labels.emptyLabel].some(label => label?.toLowerCase() === unescaped);
}

/** Keep literal text out of the reserved missing-member captions. */
export function pivotMemberCell(value: unknown, labels: PivotMemberLabels): WorksheetValue {
  if (value == null || value === '') return pivotMemberLabel(value, labels);
  const cell = toWorksheetValue(value);
  return typeof cell === 'string' && hasReservedCaption(cell, labels) ? `\\${cell}` : cell;
}

/** Recover the raw identity from a cell produced with the table's recorded labels. */
export function decodePivotMemberCell(
  value: unknown, labels: Required<PivotMemberLabels>,
): WorksheetValue | null | undefined {
  if (value === labels.nullLabel) return null;
  if (value === labels.emptyLabel) return '';
  if (typeof value === 'string' && value !== '') {
    return value.startsWith('\\') && hasReservedCaption(value, labels) ? value.slice(1) : value;
  }
  return typeof value === 'number' || typeof value === 'boolean' ? value : undefined;
}

/**
 * One distinct worksheet cell per member of a column. Excel groups blank cells
 * and text that differs only in case, so each member gets its own caption.
 */
export function distinctMemberCells(
  values: readonly unknown[], labels: PivotMemberLabels,
): (value: unknown) => WorksheetValue {
  const captions = new Map<string, WorksheetValue>();
  for (const value of values) captions.set(pivotMemberKey([value]), pivotMemberCell(value, labels));
  const distinct = distinctPivotMemberCaptions(captions);
  return value => distinct.get(pivotMemberKey([value]))!;
}

/** Allocate case-insensitively unique captions without changing member order. */
export function distinctPivotMemberCaptions<T extends WorksheetValue>(
  captions: ReadonlyMap<string, T>,
): Map<string, T | string> {
  const labels = new Map<string, T | string>();
  const used = new Set([...captions.values()].map(value => String(value).toLowerCase()));
  const nextSuffix = new Map<string, number>();
  // Rank sets output order. Typed identity decides which member owns a shared caption.
  for (const key of [...captions.keys()].sort()) {
    const value = captions.get(key)!;
    const base = String(value).toLowerCase();
    let label: T | string = value;
    let suffix = nextSuffix.get(base);
    if (suffix !== undefined) {
      do {
        label = `${value} (${suffix++})`;
      } while (used.has(label.toLowerCase()));
      used.add(label.toLowerCase());
    }
    nextSuffix.set(base, suffix ?? 2);
    labels.set(key, label);
  }
  return labels;
}
