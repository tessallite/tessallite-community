/** The branding API accepts CSS hex RGB in short or full notation. */
export function isBrandingColour(value: string | null | undefined): value is string {
  return typeof value === "string" && /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(value);
}
