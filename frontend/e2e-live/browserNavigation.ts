import type { Page } from "@playwright/test";

export interface BrowserLoginProfile {
  frontendUrl: string;
  tenantSlug: string;
  tenantEmail: string;
  tenantPassword: string;
}

/**
 * Navigate to a URL, and if the SPA redirects to /login (cookie expired or
 * not applied), sign in as the profile's own account. The demo button is not
 * used: it signs in the demo viewer, who cannot open the profile user's
 * conversations. Handles the rare case where storageState cookies are not
 * applied to the new context.
 */
export async function navigateAuthenticated(
  page: Page,
  profile: BrowserLoginProfile,
  url: string,
): Promise<void> {
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await page.waitForLoadState("networkidle");

  // If we landed on the login page, re-authenticate
  if (page.url().includes("/login")) {
    const tenantField = page.getByLabel(/Workspace \(tenant slug\)/i);
    await tenantField.waitFor({ state: "visible", timeout: 10_000 });
    await tenantField.fill(profile.tenantSlug);
    await page.getByLabel(/Email/i).fill(profile.tenantEmail);
    await page.getByLabel(/Password/i).fill(profile.tenantPassword);
    await page.getByRole("button", { name: /^Sign In$/i }).click();
    await page.waitForURL(
      (u) => !u.toString().includes("/login"),
      { timeout: 15_000 },
    );
    await page.waitForLoadState("networkidle");

    // Complete onboarding
    try {
      await page.request.post(
        `${profile.frontendUrl}/api/v1/auth/users/me/complete-onboarding`,
      );
    } catch {
      // Non-fatal
    }

    // If the target was not the root, navigate there now
    if (url !== `${profile.frontendUrl}/` && url !== profile.frontendUrl) {
      await page.goto(url, { waitUntil: "domcontentloaded" });
      await page.waitForLoadState("networkidle");
    }
  }
}
