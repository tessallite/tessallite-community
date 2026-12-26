/**
 * LIVE-FRONTEND-LOGIN-EXPLORER-001
 *
 * Login through the real form, Explorer loads the acme-demo projects/models.
 * Asserts: login succeeds (via global-setup storageState), Explorer shell
 * renders, acme-demo project visible, modely model card visible with correct
 * slug and deployed state.
 *
 * This is a read-only scenario -- no mutations, no cleanup needed.
 * Auth is pre-established by global-setup; no per-spec login.
 */
import { test, expect } from "@playwright/test";
import {
  loadProfile,
  isModelyProfile,
  getToken,
  resolveProjectId,
  resolveModel,
  projectCardBySlug,
  modelCard,
  navigateAuthenticated,
} from "./helpers";

const profile = loadProfile();

test.describe("LIVE-FRONTEND-LOGIN-EXPLORER-001", () => {
  test("login and Explorer loads acme-demo projects and models", async ({ page }) => {
    test.skip(!isModelyProfile(profile), "requires modely profile");

    // Step 1: Navigate to the frontend (already authenticated via storageState;
    // navigateAuthenticated handles fallback re-auth if cookies were not applied)
    await navigateAuthenticated(page, profile, `${profile.frontendUrl}/`);

    // Step 2: Verify Explorer shell is visible
    await expect(
      page.getByText("Projects", { exact: true }),
    ).toBeVisible({ timeout: 10_000 });
    // One main landmark: the shell's, holding the Explorer page.
    await expect(page.getByRole("main")).toHaveCount(1);

    // Step 3: Verify the acme-demo project is listed
    const token = await getToken(profile);
    const projectId = await resolveProjectId(profile, token);
    expect(projectId).toBeTruthy();

    // Step 4: Select the resolved project, regardless of project-list order.
    const projectBtn = projectCardBySlug(page, profile.projectSlug);
    await projectBtn.waitFor({ state: "visible", timeout: 20_000 });
    await projectBtn.focus();
    await page.keyboard.press("Enter");
    await expect(projectBtn).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.press("Tab");
    const pin = page.getByRole("button", { name: /^(Unpin|Pin) /i }).filter({ visible: true });
    await expect(pin.and(page.locator(":focus"))).toBeVisible();
    await page.waitForLoadState("networkidle");

    // Step 5: Verify model cards are visible after project selection
    await expect(
      page.getByText("modely").first(),
    ).toBeVisible({ timeout: 10_000 });

    // Step 6: Verify the model card shows the deployed/draft chip
    const deployedChip = page.getByText(/^Deployed$|^Draft$/i).first();
    await expect(deployedChip).toBeVisible({ timeout: 5_000 });

    const search = page.getByRole("searchbox", { name: "Search models" });
    await search.fill("modely");
    await page.getByText("modely", { exact: true }).first().click();
    await page.getByRole("button", { name: "Back to project" }).click();
    // A model with draft changes asks before it is left.
    const leave = page.getByRole("dialog", { name: "Changes not in a saved version" });
    const modelSearch = page.getByRole("searchbox", { name: "Search models" });
    await expect(leave.or(modelSearch)).toBeVisible();
    if (await leave.isVisible()) await leave.getByRole("button", { name: "Continue" }).click();
    await expect(page).toHaveURL((url) => url.searchParams.get("project") === projectId);
    await expect(page.getByText("modely", { exact: true }).first()).toBeVisible();

    await page.goto(new URL("/unknown-explorer-page", profile.frontendUrl).href);
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
    await page.getByRole("link", { name: "Workspace" }).click();
    await expect(projectBtn).toBeVisible();
    await page.getByRole("button", { name: "Account menu" }).click();
    await page.getByRole("menuitem", { name: "Welcome Tour" }).click();
    // On a short screen the tour scrolls to its action and navigation row.
    const next = page.getByRole("button", { name: "Next", exact: true });
    const size = page.viewportSize()!;
    await next.click();
    await next.click();
    await page.setViewportSize({ width: 900, height: 540 });
    await page.getByRole("heading", { name: "Build Your Model" }).hover();
    await page.mouse.wheel(0, 2000);
    await expect(page.getByRole("link", { name: "Choose a model for Measures" })).toBeInViewport();
    await expect(next).toBeInViewport({ ratio: 1 });
    await next.click();
    await page.setViewportSize(size);
    await next.click();
    const opened = page.context().waitForEvent("page");
    await page.getByRole("link", { name: "Choose a model for Endpoints" }).click();
    const explorer = await opened;
    try {
      await projectCardBySlug(explorer, profile.projectSlug).click();
      await modelCard(explorer, await resolveModel(profile, token, projectId)).click();
      await expect(explorer.getByText("JDBC / PostgreSQL Wire Protocol", { exact: true })).toBeVisible();
      await expect(explorer.getByText("XMLA / DAX", { exact: true })).toBeVisible();
    } finally {
      await explorer.close();
    }
    await expect(page.getByRole("button", { name: "Finish" })).toBeVisible();
    await page.getByRole("link", { name: /^Logo / }).press("Enter");
    await expect(projectBtn).toBeVisible();
  });

  test("keeps the Explorer recovery screen below the app bar", async ({ page }) => {
    // A stale deployment cannot load the Explorer bundle; the shell shows its own recovery screen.
    await page.route(/\/assets\/Explorer-[^/]+\.js(\?.*)?$/, (route) => route.abort());
    await navigateAuthenticated(page, profile, `${profile.frontendUrl}/`);
    // The page's recovery screen; the stale-bundle notice may also appear at the top.
    const recovery = page.getByRole("main").getByRole("alert");
    await expect(recovery).toHaveText(/A newer version of Tessallite is available\. Reload to continue\./, { timeout: 10_000 });
    const reload = recovery.getByRole("button", { name: "Reload" });
    const appBar = await page.getByRole("banner").boundingBox();
    const alert = await recovery.boundingBox();
    expect(alert!.y).toBeGreaterThanOrEqual(appBar!.y + appBar!.height);
    // Actionability checks fail when another element, such as the app bar, would receive the click.
    await reload.click({ trial: true });
  });
});
