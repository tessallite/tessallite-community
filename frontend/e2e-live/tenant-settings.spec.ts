import { test, expect } from "@playwright/test";
import { loadProfile, navigateAuthenticated } from "./helpers";

test("tenant administrator opens workspace settings before choosing a project", async ({ page }) => {
  const profile = loadProfile();
  await navigateAuthenticated(page, profile, profile.frontendUrl + "/");
  await page.getByRole("button", { name: "Account menu" }).click();
  await page.getByRole("menuitem", { name: "Tenant settings" }).click();
  await expect(page).toHaveURL(/\/admin\/settings$/);
  await expect(page.getByText(profile.tenantEmail, { exact: true }).first()).toBeVisible();
  await page.getByRole("tab", { name: "Identity provider" }).click();
  await expect(page.getByLabel("OIDC issuer URL")).toBeVisible();
  await page.getByRole("tab", { name: "Branding" }).click();
  await expect(page.getByLabel("App title")).toBeVisible();
  await page.getByRole("tab", { name: "Embed tokens" }).click();
  await expect(page.getByRole("button", { name: "Issue embed token" })).toBeVisible();
});
