// The controls accept local minutes and the database compares inclusive instants
// with microsecond precision. Keep both list and CSV on the same boundaries.
export function localInputToUtcIso(value?: string, endOfMinute = false): string | undefined {
  if (!value) return undefined;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return undefined;
  const iso = date.toISOString();
  return endOfMinute && value.length === 16 ? iso.slice(0, 17) + "59.999999Z" : iso;
}
