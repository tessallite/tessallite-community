/**
 * Canvas layout arrange — production-build baseline regression (R12 browser gate).
 *
 * Runs against a deployed frontend serving the PRODUCTION build (not Vite dev mode).
 * Exercises the real layout worker, the real ELK child worker and bounded route geometry, then asserts that the cards actually move in model space and that no failure
 * surfaces. This is the gate that caught "arrange does nothing" and the ELK nested-worker
 * constructor failure, committed so the working integration is protected.
 *
 * Coverage of the acceptance matrix:
 *   [x] Cold-start Arrange (Radial and Compact Grid) with real workers and moved
 *       model-space positions, valid completion, worker assets observed.
 *   [x] Arrange Selected moves only the selection (R04).
 *   [x] Pinning holds a card through a full arrangement (R06).
 *   [x] Route locking freezes the drawn path and survives a reload (R06, R10).
 *   [x] Selecting a relationship highlights both end cards and exposes its
 *       columns; the Joins drawer remains keyboard reachable (R09).
 *   [x] Layout preferences persist across a reload (R03, R10).
 *   [ ] Measurement-validity races (covered exhaustively in useCanvasLayout hook tests).
 *   [ ] Stale-result protection through the browser (covered in hook tests; browser-level
 *       controlled-reply race still open).
 *   [ ] Forced worker failure and recovery (still open).
 *
 * Environment:
 *   LIVE_FRONTEND_URL      the served production build (default http://localhost:3000)
 *   LIVE_MODEL_SERVICE_URL the model-service API (default http://localhost:8001)
 *   LIVE_TENANT_SLUG       (default acme-demo)
 *   LIVE_PROJECT_SLUG      (default project1)
 *   CANVAS_MODEL_SLUG      model with tables and joins (default inventory)
 *   LIVE_TENANT_EMAIL / LIVE_TENANT_PASSWORD for the global-setup login
 *
 * Working values for the local stack live in the uncommitted e2e-live/.env.local
 * (`set -a; . ./e2e-live/.env.local; set +a`). The defaults above are seed values
 * and the acme-demo password has since been rotated on the dev stack. Do not
 * discover a password by trying the login endpoint: it locks the account after a
 * few failures and every test in the run then fails on login.
 */
import { expect, test } from "@playwright/test";
import {
  apiGet,
  apiLogin,
  apiPatch,
  loadProfile,
  navigateAuthenticated,
  resolveModelId,
  resolveProjectId,
} from "./helpers";

// ---------------------------------------------------------------------------
// Saved-state isolation
// ---------------------------------------------------------------------------
//
// These tests exercise controls whose whole point is that they PERSIST: pinning
// a table, locking a route, remembering the layout options. That makes the spec
// a writer against a shared model, and the first version of it was not
// idempotent — a run pinned a table and changed the saved options, and the NEXT
// run's arrange tests then failed because a pinned card does not move. The
// failures looked like product defects and were contamination from the previous
// run.
//
// So the model's `canvas_layout` is captured once and restored after every
// test, pass or fail. Each test starts from the same saved state, and a failure
// mid-test cannot poison the ones after it or the next run.

let savedLayout: unknown;
let scope: { projectId: string; modelId: string; token: string; profile: ReturnType<typeof canvasProfile> };

function canvasProfile() {
  return { ...loadProfile(), modelSlug: process.env.CANVAS_MODEL_SLUG || "inventory" };
}

async function resolveScope() {
  const profile = canvasProfile();
  const token = await apiLogin(profile);
  const projectId = await resolveProjectId(profile, token);
  const modelId = await resolveModelId(profile, token, projectId);
  return { profile, token, projectId, modelId };
}

test.beforeAll(async () => {
  scope = await resolveScope();
  const model = await apiGet(
    `${scope.profile.modelServiceUrl}/api/v1/projects/${scope.projectId}/models/${scope.modelId}`,
    scope.token,
  );
  savedLayout = (model.body as { canvas_layout?: unknown }).canvas_layout ?? {};
});

test.afterEach(async () => {
  // Restore even when the test failed — that is the case that poisons a suite.
  await apiPatch(
    `${scope.profile.modelServiceUrl}/api/v1/projects/${scope.projectId}/models/${scope.modelId}`,
    scope.token,
    { canvas_layout: savedLayout },
  );
});

async function cardPositions(page: import("@playwright/test").Page): Promise<string[]> {
  return page
    .locator(".react-flow__node")
    .evaluateAll((nodes) =>
      nodes
        .map((node) => (node.getAttribute("data-id") || "?") + "=" + (node.style.transform || ""))
        .sort(),
    );
}

test("production build: Compact Grid and Radial move the cards with real workers", async ({ page }) => {
  const profile = {
    ...loadProfile(),
    modelSlug: process.env.CANVAS_MODEL_SLUG || "inventory",
  };
  const token = await apiLogin(profile);
  const projectId = await resolveProjectId(profile, token);
  const modelId = await resolveModelId(profile, token, projectId);
  const tenants = await apiGet(`${profile.modelServiceUrl}/api/v1/tenants/me`, token);
  const tenantId = (tenants.body as { id: string }).id;
  const builderUrl = `${profile.frontendUrl}/tenants/${tenantId}/projects/${projectId}/models/${modelId}`;

  const workerAssets: string[] = [];
  page.on("response", (response) => {
    const url = response.url();
    if (/layout\.worker/.test(url)) {
      workerAssets.push(`${response.status()} ${url.split("/").pop()}`);
    }
  });

  await navigateAuthenticated(page, profile, builderUrl);
  await expect(page.locator(".react-flow__node").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(4_000);
  expect(await page.locator(".react-flow__node").count()).toBeGreaterThan(0);

  async function arrange(preset: "Radial" | "Compact Grid"): Promise<{ before: string[]; after: string[] }> {
    const before = await cardPositions(page);
    await page.getByTitle("Layout presets").first().click();
    await page.getByText(preset, { exact: true }).first().click();
    // The batch loads the layout and placement workers on first use; allow generous settle time.
    await page.waitForTimeout(15_000);
    const after = await cardPositions(page);
    return { before, after };
  }

  const compact = await arrange("Compact Grid");
  expect(compact.after).not.toEqual(compact.before);
  await expect(page.getByText(/layout cancelled|could not|unavailable|is not a constructor/i)).toHaveCount(0);

  const radial = await arrange("Radial");
  expect(radial.after).not.toEqual(radial.before);
  await expect(page.getByText(/layout cancelled|could not|unavailable|is not a constructor/i)).toHaveCount(0);

  expect(workerAssets, "expected layout.worker to be requested").not.toHaveLength(0);
});

// ---------------------------------------------------------------------------
// The P2 control surfaces, in the real browser
// ---------------------------------------------------------------------------
//
// These exercise what the jsdom suite structurally cannot: React Flow selection
// and a real reload. Each is the end-to-end half of a rule the unit tests prove
// in isolation.
//
// Two locator rules learned from the first run, both worth stating because they
// are easy to get wrong again:
//
//  * Accessible names are matched as SUBSTRINGS by default, and this panel has
//    nested groups whose names nest too ("Layout" contains "Layout presets";
//    "Unlock Route" contains "Lock Route"). Every name here is `exact`.
//  * The panel is opened BEFORE anything is selected. Opening it afterwards
//    risks the click reaching the canvas pane, which clears the selection the
//    test just made.

async function openBuilder(page: import("@playwright/test").Page) {
  const profile = {
    ...loadProfile(),
    modelSlug: process.env.CANVAS_MODEL_SLUG || "inventory",
  };
  const token = await apiLogin(profile);
  const projectId = await resolveProjectId(profile, token);
  const modelId = await resolveModelId(profile, token, projectId);
  const tenants = await apiGet(`${profile.modelServiceUrl}/api/v1/tenants/me`, token);
  const tenantId = (tenants.body as { id: string }).id;
  const url = `${profile.frontendUrl}/tenants/${tenantId}/projects/${projectId}/models/${modelId}`;
  await navigateAuthenticated(page, profile, url);
  await expect(page.locator(".react-flow__node").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(4_000);
  // The inventory fixture lacks a configured business persona, so its setup
  // checklist is incomplete and may cover a table's click point.
  const setupClose = page.getByRole("button", { name: "Close model setup", exact: true });
  if (await setupClose.isVisible()) await setupClose.click();
  return { url, profile };
}

/** Model-space position of one card, read from React Flow's own transform. */
async function positionOf(page: import("@playwright/test").Page, index: number): Promise<string> {
  return page.locator(".react-flow__node").nth(index).evaluate((node) => (node as HTMLElement).style.transform);
}

/**
 * Click a relationship ON ITS LINE, and only one that is actually on screen.
 *
 * Two things had to be right, and both were learned the hard way:
 *
 *  * `locator.click()` targets the centre of the element's bounding box, and an
 *    orthogonal route is an L — its bounding-box centre is empty canvas, where
 *    the React Flow pane takes the click ("react-flow__pane intercepts pointer
 *    events"). A user clicks the line, so the point comes from the path's own
 *    geometry and is mapped into screen space through the SVG's CTM.
 *  * A model larger than the viewport puts some midpoints off screen, where
 *    `document.elementFromPoint` returns nothing and the click lands nowhere at
 *    all. The caller fits the view first, and this picks a relationship whose
 *    midpoint is genuinely inside the frame.
 */
async function clickRelationship(page: import("@playwright/test").Page) {
  const size = page.viewportSize();
  const points = await page.locator(".react-flow__edge-path").evaluateAll((elements) =>
    elements
      .map((element) => {
        const path = element as unknown as SVGPathElement;
        const local = path.getPointAtLength(path.getTotalLength() / 2);
        const ctm = path.getScreenCTM();
        return ctm
          ? { x: local.x * ctm.a + local.y * ctm.c + ctm.e, y: local.x * ctm.b + local.y * ctm.d + ctm.f }
          : null;
      })
      .filter((point): point is { x: number; y: number } => point !== null),
  );
  const onScreen = points.find(
    (point) =>
      point.x > 20 && point.y > 20 && point.x < (size?.width ?? 0) - 20 && point.y < (size?.height ?? 0) - 20,
  );
  expect(onScreen, "no relationship midpoint is inside the viewport").toBeTruthy();
  await page.mouse.click(onScreen!.x, onScreen!.y);
}

/** Bring the whole model into frame, so its geometry is reachable. */
async function fitView(page: import("@playwright/test").Page) {
  await page.locator(".react-flow__controls-fitview").first().click();
  await page.waitForTimeout(1_500);
}

/**
 * Select a relationship with a single click and reach the layout panel.
 *
 * A single click only selects: the Joins drawer stays closed, so the layout
 * panel in the top-left corner — and its Lock Route control — stays in view.
 * The drawer opens on a double click or from the canvas toolbar.
 */
async function selectRelationshipForPanel(page: import("@playwright/test").Page) {
  await clickRelationship(page);
  await expect(page.locator(".react-flow__edge.selected")).toHaveCount(1);
  await expect(page.getByTestId("drawer-joins")).toHaveCount(0);
  await openLayoutPanel(page);
}

async function openLayoutPanel(page: import("@playwright/test").Page) {
  await page.getByTitle("Layout presets").first().click();
  await expect(page.getByRole("button", { name: "Reroute Links", exact: true })).toBeVisible({
    timeout: 10_000,
  });
}

test("repeating an arrangement that is already applied says nothing moved", async ({ page }) => {
  test.setTimeout(150_000);
  // The engine is deterministic, so the second identical arrangement returns
  // the positions already on the canvas. It must say so instead of appearing
  // to ignore the click.
  await openBuilder(page);
  // A click during a running arrangement starts it again, and the message leaves
  // the screen after a few seconds. So repeat until one click finds it settled.
  await expect(async () => {
    const compact = page.getByRole("button", { name: "Compact Grid", exact: true });
    if (!(await compact.isVisible())) await openLayoutPanel(page);
    await compact.click();
    await expect(page.getByText("The tables are already arranged this way", { exact: false })).toBeVisible({
      timeout: 15_000,
    });
  }).toPass({ timeout: 80_000 });
});

test("Arrange Selected moves only the selected cards (R04)", async ({ page }) => {
  await openBuilder(page);
  const cards = page.locator(".react-flow__node");
  const total = await cards.count();
  expect(total).toBeGreaterThan(2);

  await openLayoutPanel(page);
  await cards.nth(0).click();

  const before = await Promise.all(Array.from({ length: total }, (_, i) => positionOf(page, i)));
  const arrangeSelected = page.getByRole("button", { name: "Arrange Selected", exact: true });
  await expect(arrangeSelected).toBeEnabled({ timeout: 10_000 });
  await arrangeSelected.click();
  await page.waitForTimeout(15_000);

  const after = await Promise.all(Array.from({ length: total }, (_, i) => positionOf(page, i)));
  const moved = after.filter((pos, i) => pos !== before[i]).length;
  // Only the selection may move. An arrangement can legitimately leave even the
  // selected card where it already was, so this is the upper bound.
  expect(moved, `only the selected card may move; ${moved} of ${total} moved`).toBeLessThanOrEqual(1);
});

test("a locked card is not moved by a full arrangement, and the rest still arrange (R06)", async ({ page }) => {
  await openBuilder(page);
  const cards = page.locator(".react-flow__node");

  await openLayoutPanel(page);
  await cards.nth(0).click();
  await page.getByRole("button", { name: "Lock Table Position", exact: true }).click();
  // The card reports the lock itself, not only the panel.
  await expect(cards.nth(0).locator("[data-pinned='true']")).toHaveCount(1, { timeout: 10_000 });

  const lockedBefore = await positionOf(page, 0);
  const othersBefore = await Promise.all([1, 2, 3].map((index) => positionOf(page, index)));

  await page.getByRole("button", { name: "Compact Grid", exact: true }).click();
  await page.waitForTimeout(15_000);

  expect(await positionOf(page, 0)).toBe(lockedBefore);

  // Reported from the running application: locking one table made the whole
  // arrangement fail ("table cards cannot be separated without moving a fixed
  // card"), so nothing moved at all. A held card must cost the user that one
  // card's placement, not the entire diagram.
  const othersAfter = await Promise.all([1, 2, 3].map((index) => positionOf(page, index)));
  expect(othersAfter.some((position, index) => position !== othersBefore[index]),
    "the unlocked cards were still arranged").toBe(true);
});

test("a locked route keeps its drawn path across a reload (R06, R10)", async ({ page }) => {
  const { url, profile } = await openBuilder(page);

  await fitView(page);
  await expect(page.locator("g[data-locked='true']")).toHaveCount(0);
  await selectRelationshipForPanel(page);

  const lock = page.getByRole("button", { name: "Lock Route", exact: true });
  await expect(lock).toBeEnabled({ timeout: 10_000 });
  await lock.click();

  const lockedGroup = page.locator("g[data-locked='true']");
  await expect(lockedGroup).toHaveCount(1, { timeout: 10_000 });
  const pathBefore = await lockedGroup.locator("path.react-flow__edge-path").first().getAttribute("d");
  expect(pathBefore, "a locked route must have a drawn path").toBeTruthy();

  // Let the debounced layout flush reach the server, then reload.
  await page.waitForTimeout(3_000);
  await navigateAuthenticated(page, profile, url);
  await expect(page.locator(".react-flow__node").first()).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(4_000);

  const reloaded = page.locator("g[data-locked='true']");
  await expect(reloaded, "the lock must survive a reload").toHaveCount(1, { timeout: 15_000 });
  expect(
    await reloaded.locator("path.react-flow__edge-path").first().getAttribute("d"),
    "the frozen path must be the path that was frozen",
  ).toBe(pathBefore);
});

test("selecting a relationship highlights both end cards and exposes its columns (R09)", async ({ page }) => {
  await openBuilder(page);
  await fitView(page);
  await clickRelationship(page);

  // Both end cards light up — the whole relationship, not just the line.
  await expect(page.locator(".react-flow__node [data-join-highlighted='true']")).toHaveCount(2, {
    timeout: 10_000,
  });

  // The connector shows which columns it joins on.
  await expect(page.locator(".react-flow__edgelabel-renderer")).toContainText("=");

  // Selecting a relationship on the canvas is a pointer action; the Joins
  // drawer is the keyboard path to every relationship.
});

test("a single click selects a relationship; a double click opens its detail", async ({ page }) => {
  await openBuilder(page);
  await fitView(page);
  await clickRelationship(page);

  await expect(page.locator(".react-flow__edge.selected")).toHaveCount(1);
  await expect(page.getByTestId("drawer-joins")).toHaveCount(0);
  await expect(page.getByTestId("reset-relationship-route")).toBeEnabled();

  // A double click on the same line opens the Joins drawer and does not zoom.
  const zoomBefore = await page.locator(".react-flow__viewport").getAttribute("style");
  const point = await page.evaluate(() => {
    const path = document.querySelector(".react-flow__edge.selected path.react-flow__edge-path") as SVGPathElement | null;
    if (!path) return null;
    const local = path.getPointAtLength(path.getTotalLength() / 2);
    const ctm = path.getScreenCTM();
    return ctm ? { x: local.x * ctm.a + local.y * ctm.c + ctm.e, y: local.x * ctm.b + local.y * ctm.d + ctm.f } : null;
  });
  expect(point, "the selected relationship has a drawn path").toBeTruthy();
  await page.mouse.dblclick(point!.x, point!.y);
  await expect(page.getByTestId("drawer-joins")).toHaveCount(1, { timeout: 10_000 });
  expect(await page.locator(".react-flow__viewport").getAttribute("style")).toBe(zoomBefore);
});

test("the connector label has no controls and the Joins drawer is keyboard reachable (R09, R13)", async ({ page }) => {
  await openBuilder(page);
  await fitView(page);
  await clickRelationship(page);

  const label = page.locator(".react-flow__edgelabel-renderer");
  await expect(label).toContainText("=");
  await expect(label.locator("button, a[href], input, select, textarea, [tabindex]:not([tabindex='-1'])")).toHaveCount(0);
  const joins = page.getByRole("button", { name: "Open the Joins drawer", exact: true });
  const previousControl = page.getByRole("button", { name: "Model annotations", exact: true });
  await previousControl.focus();
  await expect(previousControl).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(joins).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("drawer-joins")).toBeVisible();
});

test("layout preferences persist across a reload (R03, R10)", async ({ page }) => {
  const { url, profile } = await openBuilder(page);
  await openLayoutPanel(page);

  await page.getByRole("button", { name: "Left to right", exact: true }).click();
  await page.getByRole("button", { name: "Compact Grid", exact: true }).click();
  await page.waitForTimeout(15_000);
  await page.waitForTimeout(3_000);

  await navigateAuthenticated(page, profile, url);
  await expect(page.locator(".react-flow__node").first()).toBeVisible({ timeout: 30_000 });
  await openLayoutPanel(page);

  // The options that produced the last successful arrangement come back.
  await expect(page.getByRole("button", { name: "Left to right", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page.getByRole("button", { name: "Compact Grid", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
});

test("the layout worker asset is executable JavaScript, not the SPA fallback", async ({ page }) => {
  // Bug-10030: a 200 status can still be an HTML fallback instead of an asset.
  await openBuilder(page);
  await openLayoutPanel(page);
  const loaded = page.waitForResponse((response) => /layout\.worker[^/]*\.js/.test(response.url()));
  await page.getByRole("button", { name: "Compact Grid", exact: true }).click();
  const response = await loaded;
  expect(response.status()).toBe(200);
  expect(response.headers()["content-type"]).toMatch(/javascript/);
  const body = await response.text();
  expect(body.length).toBeGreaterThan(100);
  expect(body.trimStart()).not.toMatch(/^<!doctype|^<html/i);

  // The layout worker starts the ELK engine only for the arrangements that need
  // it, so check the engine files that this build names.
  const engineFiles = ["elk-api", "elk-worker"].map((name) => body.match(new RegExp(`${name}[\\w.-]*\\.js`))?.[0]);
  for (const file of engineFiles) {
    expect(file, "the layout worker names both ELK engine files").toBeTruthy();
    const engine = await page.request.get(new URL(file!, response.url()).href);
    expect(engine.status()).toBe(200);
    expect(engine.headers()["content-type"]).toMatch(/javascript/);
  }
});
