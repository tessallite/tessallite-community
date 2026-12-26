type TFn = (key: string, params?: Record<string, string>) => string;

export function pocketStatusLabel(t: TFn, status: string): string {
  const key = `pocketTables.status.${status}`;
  const translated = t(key);
  return translated === key ? humanizeToken(status) : translated;
}

export function pocketViolationLabel(t: TFn, code: string): string {
  const key = `pocketTables.violation.${code}`;
  const translated = t(key);
  return translated === key ? humanizeToken(code) : translated;
}

export function formatPocketFailureReason(t: TFn, reason: string): string {
  return reason
    .split(";")
    .map((part) => {
      const trimmed = part.trim();
      const code = trimmed.match(/^([A-Z_]+):?/)?.[1];
      if (!code) return trimmed;
      const key = `pocketTables.violation.${code}`;
      const translated = t(key);
      return translated === key ? trimmed : trimmed.replace(code, translated);
    })
    .join("; ");
}

export function humanizeToken(token: string): string {
  return token
    .replace(/_/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase()
    .replace(/^\w/, (c) => c.toUpperCase());
}
