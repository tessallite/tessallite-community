import deploymentDefaults from "./deploymentDefaults.json";

function validHttpUrl(value: string | undefined): string | null {
  const trimmed = value?.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

export function licenseUpgradeUrl(): string {
  return (
    validHttpUrl(import.meta.env.VITE_LICENSE_UPGRADE_URL as string | undefined) ??
    deploymentDefaults.licenseUpgradeUrl
  );
}

export function lookerDefaultConnection(): string {
  const configured = (import.meta.env.VITE_LOOKER_DEFAULT_CONNECTION as string | undefined)?.trim();
  return configured || deploymentDefaults.lookerDefaultConnection;
}
