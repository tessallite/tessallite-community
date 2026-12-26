function csrfCookies() {
  const cookies = document.cookie.split("; ");
  const browser = cookies.find((row) => row.startsWith("browser_csrf_token="))?.split("=")[1];
  const legacy = cookies.find((row) => row.startsWith("csrf_token="))?.split("=")[1];
  return { browser, legacy };
}

export function getCsrfToken(): string | undefined {
  const { browser, legacy } = csrfCookies();
  return browser ?? legacy;
}

export function getLegacyCsrfToken(): string | undefined {
  const { browser, legacy } = csrfCookies();
  return browser ? undefined : legacy;
}

export function hasLegacyLogoutPendingCookie(): boolean {
  return document.cookie.split("; ").includes("legacy_logout_pending=1");
}
