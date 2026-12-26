import { expect, test } from "@playwright/test";
import {
  getToken,
  loadProfile,
  navigateAuthenticated,
  resolveModelId,
  resolveProjectId,
} from "./helpers";

const profile = loadProfile();

test("loads the application and Model Builder with a configured HTTPS logo under an enforced content security policy", async ({ page }) => {
  const policyViolations: string[] = [];
  page.on("console", (message) => {
    if (message.text().includes("Content Security Policy")) policyViolations.push(message.text());
  });
  const logoUrl = "https://branding.example.test/tenant-logo.svg";
  // Keep the configured origin deterministic without changing tenant settings.
  await page.route("**/api/v1/tenants/*/branding", (route) =>
    route.fulfill({ json: { logo_url: logoUrl } }),
  );
  await page.route(logoUrl, (route) => route.fulfill({
    contentType: "image/svg+xml",
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="12" cy="12" r="10" fill="blue"/></svg>',
  }));

  await navigateAuthenticated(page, profile, `${profile.frontendUrl}/`);
  const appLogo = page.getByRole("banner").getByRole("img", { name: "Logo", exact: true });
  await expect(appLogo).toHaveAttribute("src", logoUrl);
  await expect(appLogo).toHaveJSProperty("naturalWidth", 24);

  const token = await getToken(profile);
  const projectId = await resolveProjectId(profile, token);
  const modelId = await resolveModelId(profile, token, projectId);
  const modelUrl = `${profile.frontendUrl}/tenants/${profile.tenantSlug}/projects/${projectId}/models/${modelId}`;
  await navigateAuthenticated(page, profile, modelUrl);
  const builderLogo = page.getByTestId("model-builder-header").getByRole("img", { name: "Logo", exact: true });
  await expect(builderLogo).toHaveAttribute("src", logoUrl);
  await expect(builderLogo).toHaveJSProperty("naturalWidth", 24);
  expect(policyViolations).toEqual([]);

  const injectedScriptRan = await page.evaluate(() => {
    const script = document.createElement("script");
    script.textContent = "document.documentElement.dataset.injectedScript = 'ran'";
    document.head.append(script);
    return document.documentElement.dataset.injectedScript === "ran";
  });
  expect(injectedScriptRan).toBe(false);
});

test("renders inline chart styles and blocks external CSS resource requests from answers", async ({ page }) => {
  const token = await getToken(profile);
  const projectId = await resolveProjectId(profile, token);
  const conversation = { id: "chart-conversation", title: "Revenue chart", model_personas: {} };
  const agentPath = `**/api/v1/projects/${projectId}/agent`;
  await page.route(`${agentPath}/config`, (route) => route.fulfill({ json: { enabled: true } }));
  await page.route(`${agentPath}/selectable-models`, (route) => route.fulfill({ json: [] }));
  await page.route(`${agentPath}/conversations`, (route) => route.fulfill({ json: [conversation] }));
  await page.route(`${agentPath}/conversations/${conversation.id}`, (route) => route.fulfill({ json: conversation }));

  const resourceUrl = "https://charts.example.test/chart-background.png";
  const requests: string[] = [];
  await page.route(resourceUrl, (route) => {
    requests.push(route.request().url());
    return route.fulfill({ status: 204 });
  });
  const blockedByPolicy: string[] = [];
  page.on("console", (message) => {
    if (message.text().includes(resourceUrl) && message.text().includes("Content Security Policy")) {
      blockedByPolicy.push(message.text());
    }
  });
  await page.route(`${agentPath}/conversations/${conversation.id}/turns`, (route) => route.fulfill({
    json: [{
      id: "chart-turn",
      conversation_id: conversation.id,
      user_message: "Show revenue as a chart",
      answer_text: "Revenue by region",
      status: "ok",
      rendered_output: `<div class="revenue-preview">
        <style>.revenue-preview { background-image: url("${resourceUrl}"); }</style>
        <table class="charts-css column"><tbody><tr><td style="--size: 0.5">1200</td></tr></tbody></table>
      </div>`,
    }],
  }));

  const chatUrl = `${profile.frontendUrl}/tenants/${profile.tenantSlug}/projects/${projectId}/agent`;
  await navigateAuthenticated(page, profile, `${chatUrl}?conversation=${conversation.id}`);
  const cell = page.frameLocator('iframe[title="Rendered answer output"]').getByText("1200", { exact: true });
  await expect(cell).toBeVisible();
  await expect(cell).toHaveCSS("background-color", "rgba(240, 50, 50, 0.75)");
  await expect.poll(() => blockedByPolicy.length).toBeGreaterThan(0);
  expect(requests).toEqual([]);
});
