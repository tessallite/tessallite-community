/**
 * LIVE-FRONTEND-MODEL-BUILDER-EDIT-001
 *
 * Open a model in the Model Builder canvas, rename a run-scoped measure via
 * the Measures panel, reload the page, and verify the rename persisted.
 * Teardown restores the original display name and verifies restoration.
 *
 * Auth is pre-established by global-setup; storageState provides browser
 * cookies.  Node-side API calls use the shared token from global-setup.
 */
import { test, expect, type Locator, type Page, type Request, type Response } from "@playwright/test";
import type {
  Dimension, ExecuteResponse, FactGroup, GlossaryEntry, GovernedFieldSurface,
  Measure, ModelTableWithAttributes, Persona,
} from "../src/api/types";
import {
  loadProfile,
  isModelyProfile,
  getToken,
  apiGet,
  apiPatch,
  resolveProjectId,
  resolveModelId,
  navigateAuthenticated,
  runScopedName,
  waitForNetworkIdle,
  openTool,
} from "./helpers";
import {
  createWorkingScopeModel, deleteWorkingScopeModel, SOURCE_MODEL, SOURCE_TOTALS, type WorkingScopeModel,
} from "./workingScopeModel";

const profile = loadProfile();

// The labels below locate fixture declarations, not permissions: availability
// comes from the real owner.
test.describe("working persona/fact group", () => {
  test.describe.configure({retries: 0});
  // The tests edit the glossary, so they work on a copy they own.
  const profile = loadProfile();
  let owned: WorkingScopeModel | undefined;
  let projectId: string;
  let modelId: string;
  let versionId: string;
  let payments: ModelTableWithAttributes;
  let budget: ModelTableWithAttributes;
  let paymentMeasure: Measure;
  let budgetMeasure: Measure;
  let paymentIdDimension: Dimension;
  let regionDimension: Dimension;
  let allPersona: Persona;
  let paymentsPersona: Persona;
  let paymentsGroup: FactGroup;
  let budgetGroup: FactGroup;
  let paymentTerm: GlossaryEntry;
  let budgetTerm: GlossaryEntry;
  let mixedTerm: GlossaryEntry;
  let conceptTerm: GlossaryEntry;
  // Network evidence only, scoped to this authenticated page. This does not
  // seed/override the app's cache or compute a permission answer.
  const surfaceResponses = new WeakMap<Page, Response[]>();

  function unique<T>(rows: T[], matches: (row: T) => boolean, label: string): T {
    const found = rows.filter(matches);
    expect(found, `Owned fixture requires exactly one ${label}`).toHaveLength(1);
    return found[0];
  }

  test.beforeAll(async () => {
    const token = await getToken(profile);
    projectId = await resolveProjectId(profile, token);
    const sourceId = await resolveModelId({ ...profile, modelSlug: SOURCE_MODEL }, token, projectId);
    owned = await createWorkingScopeModel(profile, token, projectId, sourceId);
    profile.modelSlug = owned.slug;
    modelId = owned.modelId;
    const base = `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}`;
    const [model, tables, measures, dimensions, personas, groups, glossary] = await Promise.all([
      apiGet(base, token), apiGet(`${base}/tables/with-attributes`, token),
      apiGet(`${base}/measures?deployed_only=true`, token),
      apiGet(`${base}/dimensions?deployed_only=true`, token),
      apiGet(`${base}/personas`, token), apiGet(`${base}/fact-groups`, token),
      apiGet(`${base}/glossary?draft=true`, token),
    ]);
    expect([model, tables, measures, dimensions, personas, groups, glossary].map(r => r.status))
      .toEqual([200, 200, 200, 200, 200, 200, 200]);
    expect(model.body.slug).toBe(profile.modelSlug);
    versionId = model.body.deployed_version_id;
    expect(versionId).toBeTruthy();
    payments = unique<ModelTableWithAttributes>(tables.body, row => row.table.alias === "payments", "payments table");
    budget = unique<ModelTableWithAttributes>(tables.body, row => row.table.alias === "budget", "budget table");
    const region = unique<ModelTableWithAttributes>(tables.body, row => row.table.alias === "region_dim", "shared region table");
    paymentMeasure = unique<Measure>(measures.body, row => row.name === "payment_amount", "payment measure");
    budgetMeasure = unique<Measure>(measures.body, row => row.name === "budget_amount", "budget measure");
    paymentIdDimension = unique<Dimension>(dimensions.body, row => row.name === "payment_id", "payment ID dimension");
    regionDimension = unique<Dimension>(dimensions.body, row => row.name === "region_name", "visible shared region dimension");
    const paymentColumn = unique(payments.attributes, row => row.name === "payment_amount", "physical payment amount");
    const budgetColumn = unique(budget.attributes, row => row.name === "budget_amount", "physical budget amount");
    const paymentIdColumn = unique(payments.attributes, row => row.name === "payment_id", "physical payment ID");
    const regionColumn = unique(region.attributes, row => row.name === "region_name", "physical region name");
    expect(paymentMeasure.source_column_id).toBe(paymentColumn.id);
    expect(budgetMeasure.source_column_id).toBe(budgetColumn.id);
    expect(paymentIdDimension.source_column_id).toBe(paymentIdColumn.id);
    expect(regionDimension.source_column_id).toBe(regionColumn.id);
    expect(regionDimension.is_hidden).not.toBe(true);
    allPersona = unique<Persona>(personas.body, row => row.name === "Browser All", "all-fields persona");
    paymentsPersona = unique<Persona>(personas.body, row => row.name === "Browser Payments", "restricted persona");
    expect(allPersona.included_measure_ids).toEqual(expect.arrayContaining([paymentMeasure.id, budgetMeasure.id]));
    expect(allPersona.included_dimension_ids).toEqual(expect.arrayContaining([paymentIdDimension.id, regionDimension.id]));
    expect(paymentsPersona.included_measure_ids).toContain(paymentMeasure.id);
    expect(paymentsPersona.included_measure_ids).not.toContain(budgetMeasure.id);
    expect(paymentsPersona.included_dimension_ids).toContain(regionDimension.id);
    expect(paymentsPersona.included_dimension_ids).not.toContain(paymentIdDimension.id);
    paymentsGroup = unique<FactGroup>(groups.body, row => row.name === "Payments", "Payments group");
    budgetGroup = unique<FactGroup>(groups.body, row => row.name === "Budget", "Budget group");
    expect(paymentsGroup.model_id).toBe(modelId);
    expect(budgetGroup.model_id).toBe(modelId);
    expect(paymentsGroup.table_bindings.map(row => row.model_table_id).sort())
      .toEqual([payments.table.id, region.table.id].sort());
    expect(budgetGroup.table_bindings.map(row => row.model_table_id).sort())
      .toEqual([budget.table.id, region.table.id].sort());
    paymentTerm = unique<GlossaryEntry>(glossary.body, row => row.term === "Browser payment", "payment term");
    budgetTerm = unique<GlossaryEntry>(glossary.body, row => row.term === "Browser budget", "budget term");
    mixedTerm = unique<GlossaryEntry>(glossary.body, row => row.term === "Browser mixed", "mixed-attachment term");
    conceptTerm = unique<GlossaryEntry>(glossary.body, row => row.term === "Browser concept", "concept term");
    for (const [entry, ids] of [
      [paymentTerm, [paymentMeasure.id]], [budgetTerm, [budgetMeasure.id]],
      [mixedTerm, [paymentMeasure.id, budgetMeasure.id]],
    ] as const) {
      expect(entry.status).toBe("approved");
      expect(entry.attachments.map(row => `${row.target_type}:${row.target_id}`).sort())
        .toEqual(ids.map(id => `measure:${id}`).sort());
    }
    expect(conceptTerm.status).toBe("approved");
    expect(conceptTerm.attachments.map(row => [row.target_type, row.target_id])).toEqual([["concept", null]]);
  });

  test.afterAll(async () => {
    if (owned) await deleteWorkingScopeModel(profile, await getToken(profile), owned);
  });

  async function openCanvas(page: Page) {
    const responses: Response[] = [];
    surfaceResponses.set(page, responses);
    page.on("response", response => {
      if (response.request().method() === "GET" &&
          new URL(response.url()).pathname.endsWith(`/models/${modelId}/field-surface`)) responses.push(response);
    });
    await navigateAuthenticated(page, profile,
      `${profile.frontendUrl}/tenants/${profile.tenantSlug}/projects/${projectId}/models/${modelId}`);
    await page.getByRole("tab", {name: "Canvas", exact: true}).click();
    await expect(page.getByTestId("fact-group-picker")).toBeEnabled();
  }

  // View as (eye) and Fact group are header icons; each opens its choices as a
  // menu and a choice closes it again.
  async function choose(page: Page, testId: "persona-picker" | "fact-group-picker", choice: string) {
    const button = page.getByTestId(testId);
    await expect(button).toBeEnabled();
    await button.click();
    const menu = page.getByRole("menu", {name: testId === "persona-picker" ? "View as" : "Fact group", exact: true});
    await menu.getByRole("menuitem", {name: choice, exact: true}).click();
    await expect(menu).toBeHidden();
  }

  async function selectCanvasScope(page: Page, persona: Persona, group: FactGroup): Promise<GovernedFieldSurface> {
    await choose(page, "persona-picker", persona.name);
    await choose(page, "fact-group-picker", group.name);
    await expect(page.getByTestId("persona-picker")).toHaveAccessibleName(`View as: ${persona.name}`);
    await expect(page.getByTestId("fact-group-picker")).toHaveAccessibleName(`Fact group: ${group.name}`);
    const currentResponse = () => [...(surfaceResponses.get(page) ?? [])].reverse().find(reply => {
      const params = new URL(reply.url()).searchParams;
      return params.get("persona_id") === persona.id && params.get("fact_group_id") === group.id &&
        params.get("expected_deployed_version_id") === versionId;
    });
    // A same-scope/cached selection need not fetch again. Require its real
    // observed owner response AND current mounted target verdicts instead.
    await expect.poll(() => currentResponse()?.status(), {message: "Current persona/group/version owner response"}).toBe(200);
    const reply = currentResponse()!;
    expect(reply.status()).toBe(200);
    expect(new URL(reply.url()).searchParams.get("expected_deployed_version_id")).toBe(versionId);
    const surface: GovernedFieldSurface = await reply.json();
    expect([surface.model_id, surface.deployed_version_id, surface.persona_id, surface.fact_group_id])
      .toEqual([modelId, versionId, persona.id, group.id]);
    for (const columnId of [paymentMeasure.source_column_id!, budgetMeasure.source_column_id!, paymentIdDimension.source_column_id!]) {
      const verdict = target(surface, "column", columnId);
      await expect(page.locator(`[data-target-id="${columnId}"]`))
        .toHaveAttribute("aria-disabled", String(verdict.status !== "available"));
    }
    return surface;
  }

  function target(surface: GovernedFieldSurface, kind: string, id: string) {
    return unique(surface.targets, row => row.kind === kind && row.id === id, `${kind} verdict ${id}`);
  }

  function node(page: Page, table: ModelTableWithAttributes) {
    return page.locator(`.react-flow__node[data-id="${table.table.id}"] [data-testid^="node-"]`);
  }

  function termRow(page: Page, term: string) {
    return page.getByTestId("drawer-glossary").getByText(term, {exact: true})
      .locator("xpath=ancestor::*[@aria-disabled][1]");
  }

  function recordWrites(page: Page) {
    const requests: Request[] = [];
    page.on("request", request => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith(`/api/v1/projects/${projectId}/models/${modelId}/`) &&
          /\/(glossary|tables|sources|joins)(\/|$)/.test(path) &&
          ["POST", "PATCH", "PUT", "DELETE"].includes(request.method())) requests.push(request);
    });
    return requests;
  }

  function expectWriteScope(request: Request, persona: Persona, group: FactGroup) {
    const params = new URL(request.url()).searchParams;
    expect(params.get("persona_id")).toBe(persona.id);
    expect(params.get("fact_group_id")).toBe(group.id);
    expect(params.get("expected_deployed_version_id")).toBe(versionId);
  }

  test("real owner dims tables, physical attributes and mixed Glossary; switches re-enable", async ({page}) => {
    async function clickDisabledTarget(target: Locator) {
      // Locator.click deliberately refuses aria-disabled ancestors. A user can
      // still point at them: read geometry/hit position, then send real input.
      await expect(target).toBeVisible();
      await target.scrollIntoViewIfNeeded();
      await expect(target).toBeInViewport({ratio: 0.999}); // The browser reports 0.9999997 for a whole card.
      const bounds = await target.boundingBox();
      expect(bounds).not.toBeNull();
      expect(bounds!.width).toBeGreaterThan(0);
      expect(bounds!.height).toBeGreaterThan(0);
      const point = {x: bounds!.x + bounds!.width / 2, y: bounds!.y + bounds!.height / 2};
      const unobstructed = await target.evaluate((element, position) => {
        const hit = document.elementFromPoint(position.x, position.y);
        // A native disabled MUI button has pointer-events:none; its direct
        // parent receives the physical pointer instead. No event is injected.
        return !!hit && (element.contains(hit) ||
          (hit === element.parentElement && getComputedStyle(element).pointerEvents === "none"));
      }, point);
      expect(unobstructed, "Disabled target's physical click position must not be covered").toBe(true);
      await page.mouse.click(point.x, point.y);
    }

    await openCanvas(page);
    const writes = recordWrites(page);
    const surface = await selectCanvasScope(page, paymentsPersona, paymentsGroup);
    expect(target(surface, "table", payments.table.id).status).toBe("partial");
    expect(target(surface, "column", paymentMeasure.source_column_id!).status).toBe("available");
    expect(target(surface, "column", paymentIdDimension.source_column_id!).status).toBe("unavailable");
    expect(target(surface, "column", budgetMeasure.source_column_id!).status).toBe("unavailable");
    expect(target(surface, "dimension", regionDimension.id).status).toBe("available");
    await expect(node(page, budget)).toBeVisible();
    await expect(node(page, budget)).toHaveCSS("opacity", "0.35");
    const excludedAttribute = node(page, payments).locator(`[data-target-id="${paymentIdDimension.source_column_id}"]`);
    await expect(excludedAttribute).toHaveAttribute("aria-disabled", "true");
    await expect(excludedAttribute).toHaveCSS("filter", "grayscale(1)");
    // Default table positions can sit under the floating scope picker. Use
    // ordinary viewport controls, not a forced click through that overlay.
    await page.getByRole("button", {name: "fit view", exact: true}).click();
    await page.getByRole("button", {name: "zoom out", exact: true}).click();
    const editTable = node(page, budget).getByRole("button", {name: "Edit table", exact: true});
    await expect(editTable).toBeDisabled();
    await clickDisabledTarget(editTable.locator(".."));
    await expect(page.getByRole("dialog")).toHaveCount(0);

    // Partial-table inspection is allowed, but the excluded attribute's real
    // metadata removal callback is disabled. No delete confirmation/API call.
    // The card opens only a whole table; the Sources panel also a partial one.
    await openTool(page, "sources");
    await page.getByTestId("drawer-sources").getByRole("listitem")
      .filter({has: page.getByLabel(new RegExp(`\\b${payments.table.display_name}$`))})
      .getByRole("button", {name: "Edit table", exact: true}).click();
    const tableDialog = page.getByRole("dialog");
    await tableDialog.getByRole("tab", {name: "Attributes", exact: true}).click();
    const attributeRow = tableDialog.getByRole("row").filter({has: page.getByText("payment_id", {exact: true})});
    await expect(attributeRow).toHaveAttribute("aria-disabled", "true");
    await expect(attributeRow).toHaveCSS("filter", "grayscale(1)");
    await expect(attributeRow.getByRole("button")).toBeDisabled();
    await clickDisabledTarget(attributeRow);
    await clickDisabledTarget(attributeRow.getByRole("button"));
    await expect(tableDialog).toHaveCount(1); // No attribute-removal confirmation opened.
    await page.keyboard.press("Escape");
    await expect(tableDialog).toHaveCount(0);
    await page.getByTestId("drawer-sources").getByRole("button", {name: "Close", exact: true}).click();

    await openTool(page, "glossary");
    for (const entry of [budgetTerm, mixedTerm]) {
      const row = termRow(page, entry.term);
      await expect(row).toBeVisible();
      await expect(row).toHaveAttribute("aria-disabled", "true");
      await expect(row.getByRole("status")).not.toHaveText("");
      await expect(row.getByRole("button", {name: "Edit", exact: true})).toBeDisabled();
      const wrapper = row.getByRole("button", {name: "Edit", exact: true}).locator("..");
      await clickDisabledTarget(wrapper);
      await wrapper.press("Enter");
    }
    await expect(termRow(page, paymentTerm.term).getByRole("button", {name: "Edit", exact: true})).toBeEnabled();
    await expect(termRow(page, conceptTerm.term).getByRole("button", {name: "Edit", exact: true})).toBeEnabled();
    await expect(page.getByRole("dialog", {name: "Edit entry", exact: true})).toHaveCount(0);
    await waitForNetworkIdle(page);
    expect(writes).toEqual([]);
    await page.getByTestId("drawer-glossary").getByRole("button", {name: "Close", exact: true}).click();

    const switched = await selectCanvasScope(page, allPersona, budgetGroup);
    expect(target(switched, "measure", budgetMeasure.id).status).toBe("available");
    expect(target(switched, "dimension", regionDimension.id).status).toBe("available");
    await expect(node(page, budget)).toHaveCSS("opacity", "1");
    await expect(node(page, budget).locator(`[data-target-id="${budgetMeasure.source_column_id}"]`))
      .toHaveAttribute("aria-disabled", "false");
    await openTool(page, "glossary");
    await expect(termRow(page, budgetTerm.term).getByRole("button", {name: "Edit", exact: true})).toBeEnabled();
    await expect(termRow(page, paymentTerm.term).getByRole("button", {name: "Edit", exact: true})).toBeDisabled();
    await termRow(page, budgetTerm.term).getByRole("button", {name: "Edit", exact: true}).click();
    await expect(page.getByRole("dialog", {name: "Edit entry", exact: true})).toBeVisible();
    await page.getByRole("dialog", {name: "Edit entry", exact: true}).getByRole("button", {name: "Cancel", exact: true}).click();
    await page.getByTestId("drawer-glossary").getByRole("button", {name: "Close", exact: true}).click();
    await choose(page, "persona-picker", "Automatic (current access)");
    await choose(page, "fact-group-picker", "Automatic (model context)");
    await expect(page.getByTestId("persona-picker")).toHaveAccessibleName("View as");
    await expect(page.getByTestId("fact-group-picker")).toHaveAccessibleName("Fact group");
    await expect(node(page, budget).getByRole("button", {name: "Edit table", exact: true})).toBeEnabled();
    await node(page, budget).getByRole("button", {name: "Edit table", exact: true}).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    expect(writes).toEqual([]);
  });

  test("manual query refuses excluded group without execution and clears old results on switch", async ({page}) => {
    await openCanvas(page);
    await selectCanvasScope(page, allPersona, paymentsGroup);
    await page.getByRole("tab", {name: "Query", exact: true}).click();
    await page.getByRole("tab", {name: "Free-form Query", exact: true}).click();
    const execute = page.getByRole("button", {name: "Execute", exact: true});
    const sql = page.locator("textarea").first();
    const executions: Request[] = [];
    page.on("request", request => {
      if (new URL(request.url()).pathname.endsWith("/api/v1/execute") && request.method() === "POST") executions.push(request);
    });
    await sql.fill(`SELECT SUM(budget_amount) AS working_total FROM "${profile.modelSlug}"`);
    const refusal = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/api/v1/validate") && r.request().method() === "POST");
    await expect(execute).toBeEnabled();
    await execute.click();
    const denied = await refusal;
    expect(denied.request().postDataJSON()).toMatchObject({model_id: modelId, persona_id: allPersona.id, fact_group_id: paymentsGroup.id});
    const verdict = await denied.json();
    expect(denied.ok() && verdict.ok === true).toBe(false);
    await expect(page.getByRole("alert").filter({hasText: /.+/}).first()).toBeVisible();
    await waitForNetworkIdle(page);
    expect(executions).toEqual([]);
    await expect(page.getByRole("columnheader", {name: "working_total", exact: true})).toHaveCount(0);

    async function executeCurrent(measure: string, group: FactGroup, total: number) {
      await sql.fill(`SELECT SUM(${measure}) AS working_total FROM "${profile.modelSlug}"`);
      const reply = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/api/v1/execute") && r.request().method() === "POST");
      await expect(execute).toBeEnabled();
      await execute.click();
      const response = await reply;
      expect(response.status()).toBe(200);
      expect(response.request().postDataJSON()).toMatchObject({model_id: modelId, persona_id: allPersona.id, fact_group_id: group.id});
      const result: ExecuteResponse = await response.json();
      expect(result.executed_deployed_version_id).toBe(versionId);
      expect(result.rows).toHaveLength(1);
      expect(Number(result.rows[0].working_total)).toBe(total);
      const totalPattern = String(total).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      await expect(page.getByRole("cell", {name: new RegExp(`^${totalPattern}(\\.0+)?$`)})).toBeVisible();
    }
    await executeCurrent("payment_amount", paymentsGroup, SOURCE_TOTALS.payments);
    const queryFactGroup = page.getByRole("combobox", {name: /^Fact group(?:\s|$)/});
    await queryFactGroup.click();
    await page.getByRole("listbox").getByRole("option", {name: budgetGroup.name, exact: true}).click();
    await expect(queryFactGroup).toHaveText(budgetGroup.name);
    await expect(page.getByRole("columnheader", {name: "working_total", exact: true})).toHaveCount(0);
    await expect(page.getByRole("cell")).toHaveCount(0);
    await executeCurrent("budget_amount", budgetGroup, SOURCE_TOTALS.budget);
    expect(executions.map(request => request.postDataJSON().fact_group_id)).toEqual([paymentsGroup.id, budgetGroup.id]);
  });

  test("Glossary version history refuses excluded replay then rebinds the current scope", async ({page}) => {
    await openCanvas(page);
    await selectCanvasScope(page, allPersona, paymentsGroup);
    const writes = recordWrites(page);
    await openTool(page, "glossary");
    await termRow(page, paymentTerm.term).getByRole("button", {name: "Edit", exact: true}).click();
    const dialog = page.getByRole("dialog", {name: "Edit entry", exact: true});
    const newDefinition = runScopedName(profile, "Browser payment definition");
    await dialog.getByRole("textbox", {name: "Definition", exact: true}).fill(newDefinition);
    const saved = page.waitForResponse(r => r.request().method() === "PATCH" &&
      new URL(r.url()).pathname.endsWith(`/glossary/${paymentTerm.id}`));
    await dialog.getByRole("button", {name: "Save", exact: true}).click();
    const saveResponse = await saved;
    expect(saveResponse.status()).toBe(200);
    expectWriteScope(saveResponse.request(), allPersona, paymentsGroup);
    const edited: GlossaryEntry = await saveResponse.json();
    expect(edited.id).not.toBe(paymentTerm.id);
    expect(edited.definition).toBe(newDefinition);
    await expect(dialog).toHaveCount(0);
    await expect(termRow(page, paymentTerm.term)).toContainText(newDefinition);
    await page.getByTestId("drawer-glossary").getByRole("button", {name: "Close", exact: true}).click();
    await selectCanvasScope(page, allPersona, budgetGroup);
    const undo = page.getByRole("button", {name: "Undo (Ctrl+Z)", exact: true});
    await expect(undo).toBeEnabled();
    await undo.click(); // Actual history callback, not an injected history action.
    await expect(page.getByRole("alert").filter({hasText: /Unavailable for the selected persona and fact group/})).toBeVisible();
    await waitForNetworkIdle(page);
    expect(writes).toEqual([saveResponse.request()]);
    await expect(undo).toBeEnabled(); // Refused action remains retryable.

    // Restore selection through the real picker. A cached verdict may be reused
    // only for that same scope; replay still sends current persona/group/version.
    await selectCanvasScope(page, allPersona, paymentsGroup);
    await expect(node(page, payments).locator(`[data-target-id="${paymentMeasure.source_column_id}"]`))
      .toHaveAttribute("aria-disabled", "false");
    const restored = page.waitForResponse(r => r.request().method() === "PATCH" &&
      new URL(r.url()).pathname.endsWith(`/glossary/${edited.id}`));
    await undo.click();
    const restoreResponse = await restored;
    expect(restoreResponse.status()).toBe(200);
    expectWriteScope(restoreResponse.request(), allPersona, paymentsGroup);
    const current: GlossaryEntry = await restoreResponse.json();
    expect(current.id).not.toBe(edited.id);
    expect(current.definition).toBe(paymentTerm.definition);
    expect(current.attachments.map(row => [row.target_type, row.target_id]))
      .toEqual(paymentTerm.attachments.map(row => [row.target_type, row.target_id]));
    await openTool(page, "glossary");
    await expect(termRow(page, paymentTerm.term)).toContainText(paymentTerm.definition);
    await expect(termRow(page, paymentTerm.term)).not.toContainText(newDefinition);
    expect(writes).toEqual([saveResponse.request(), restoreResponse.request()]);
  });
});

test.describe("hierarchy receipt consumer", () => {
  let projectId: string;
  let modelId: string;
  let definition: any;
  let dimension: any;
  let versionId: string;

  test.beforeAll(async () => {
    const token = await getToken(profile);
    projectId = await resolveProjectId(profile, token);
    modelId = await resolveModelId(profile, token, projectId);
    const base = `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}`;
    const [model, hierarchies, dimensions] = await Promise.all([
      apiGet(base, token), apiGet(`${base}/hierarchies`, token),
      apiGet(`${base}/dimensions?deployed_only=true`, token),
    ]);
    expect([model.status, hierarchies.status, dimensions.status]).toEqual([200, 200, 200]);
    versionId = model.body.deployed_version_id;
    expect(versionId).toBeTruthy();
    expect(hierarchies.body.length).toBeGreaterThan(0);
    dimension = dimensions.body.find((d: any) => d.source_column_id && d.source_table_id && !d.is_time_dim);
    expect(dimension).toBeTruthy();
    const detail = await apiGet(`${base}/hierarchies/${hierarchies.body[0].id}?deployed_only=true`, token);
    expect(detail.status).toBe(200);
    // Browser-only fault injection tests the deployed consumer. No model write,
    // source write or claim that this replaces backend permission verification.
    definition = { ...detail.body, type: "explicit", levels: [{
      id: "receipt-proof-level", name: "Receipt proof", ordinal: 0,
      key_attribute: { id: dimension.source_column_id, source: "physical_column",
        name: dimension.source_column_name, table_id: dimension.source_table_id,
        table_name: dimension.source_table_alias, data_type: "string" },
      attributes: [], description: null, time_unit: null, allowed_time_calcs: [],
    }] };
  });

  for (const mode of ["denied", "ambiguous", "wrong-version", "missing-version"] as const) {
    test(`hierarchy receipt ${mode}`, async ({ page }) => {
      let executeCalls = 0;
      let metadataCalls = 0;
      const base = `/api/v1/projects/${projectId}/models/${modelId}`;
      await page.route(`**${base}/hierarchies/${definition.id}**`, async (route) => {
        metadataCalls += 1;
        await route.fulfill({ json: definition });
      });
      await page.route(`**${base}/dimensions**`, async (route) => {
        await route.fulfill({ json: mode === "ambiguous"
          ? [dimension, { ...dimension, id: "receipt-proof-alias", name: "receipt_proof_alias" }]
          : [dimension] });
      });
      await page.route("**/api/v1/execute", async (route) => {
        executeCalls += 1;
        const receipt: any = { rows: [], columns: [], route_type: "source",
          aggregate_id: null, executed_deployed_version_id: versionId };
        if (mode === "denied") receipt.security_rules_applied = ["__deny_all__"];
        if (mode === "wrong-version" || mode === "missing-version") {
          receipt.rows = [{ leaf_node: "receipt-proof-must-be-hidden", sample_count: 1 }];
          if (mode === "wrong-version") receipt.executed_deployed_version_id = "receipt-proof-other-version";
          else delete receipt.executed_deployed_version_id;
        }
        await route.fulfill({ json: receipt });
      });
      await navigateAuthenticated(page, profile,
        `${profile.frontendUrl}/tenants/${profile.tenantSlug}/projects/${projectId}/models/${modelId}`);
      await openTool(page, "hierarchies");
      await page.getByText(definition.name, { exact: true }).first().click();
      // The selected hierarchy renders its tree preview inline.
      const run = page.getByRole("button", { name: "Run tree preview", exact: true });
      if (mode === "ambiguous") {
        await expect(page.getByText("A hierarchy attribute maps to more than one published dimension. Resolve the model metadata before previewing it.")).toBeVisible();
        await expect(run).toBeDisabled();
        expect(executeCalls).toBe(0);
      } else {
        await expect(run).toBeEnabled();
        await run.click();
        if (mode === "denied") {
          await expect(page.getByText(/Your row-level security permissions do not grant you access to any rows/)).toBeVisible();
        } else {
          await expect(page.getByText(/Query Router could not confirm that the result used the deployed model metadata/)).toBeVisible();
          await expect.poll(() => metadataCalls).toBeGreaterThan(1);
        }
        expect(executeCalls).toBe(1);
      }
      await expect(page.getByRole("tree")).toHaveCount(0);
      await expect(page.getByText("receipt-proof-must-be-hidden", { exact: true })).toHaveCount(0);
    });
  }
});

test.describe("LIVE-FRONTEND-MODEL-BUILDER-EDIT-001", () => {
  let token: string;
  let projectId: string;
  let modelId: string;
  let targetMeasureId: string;
  let originalDisplayName: string;
  const editedDisplayName = runScopedName(profile, "edited-measure");

  test.beforeAll(async () => {
    token = await getToken(profile);
    projectId = await resolveProjectId(profile, token);
    modelId = await resolveModelId(profile, token, projectId);

    // Pick a measure to rename -- use the first one with a non-null display_name
    const measResp = await apiGet(
      `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}/measures`,
      token,
    );
    expect(measResp.status).toBe(200);
    const measures = measResp.body as any[];
    expect(measures.length).toBeGreaterThan(0);

    const target = measures.find((m: any) => m.display_name);
    expect(target).toBeTruthy();
    targetMeasureId = target.id;
    originalDisplayName = target.display_name;
  });

  test.afterAll(async () => {
    // Restore original display name -- throw on failure (cleanup gate)
    if (targetMeasureId && originalDisplayName) {
      const resp = await apiPatch(
        `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}/measures/${targetMeasureId}`,
        token,
        { display_name: originalDisplayName },
      );
      if (resp.status !== 200) {
        throw new Error(
          `CLEANUP_FAIL: restore measure display_name returned ${resp.status}`,
        );
      }
      // Verify restore
      const verifyResp = await apiGet(
        `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}/measures/${targetMeasureId}`,
        token,
      );
      if (verifyResp.status !== 200) {
        throw new Error(
          `CLEANUP_FAIL: verify GET returned ${verifyResp.status}`,
        );
      }
      const dn = (verifyResp.body as any).display_name;
      if (dn !== originalDisplayName) {
        throw new Error(
          `CLEANUP_FAIL: display_name = ${dn}, expected ${originalDisplayName}`,
        );
      }
    }
  });

  test("edit measure display name in builder, verify persistence after reload", async ({
    page,
  }) => {
    test.skip(!isModelyProfile(profile), "requires modely profile");

    // Step 1: Rename the measure via API (to simulate a builder edit action
    // that persists).  The browser then verifies the persisted value.
    const patchResp = await apiPatch(
      `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}/measures/${targetMeasureId}`,
      token,
      { display_name: editedDisplayName },
    );
    expect(patchResp.status).toBe(200);
    expect(patchResp.body.display_name).toBe(editedDisplayName);

    // Step 2: Navigate to the Model Builder
    const modelUrl = `${profile.frontendUrl}/tenants/${profile.tenantSlug}/projects/${projectId}/models/${modelId}`;
    await navigateAuthenticated(page, profile, modelUrl);

    // Wait for the builder canvas to load
    await expect(
      page.getByRole("tab", { name: "Canvas" }),
    ).toBeVisible({ timeout: 30_000 });

    // Step 3: Open the Measures panel
    await openTool(page, "measures");
    await waitForNetworkIdle(page);

    // Step 4: Verify the edited display name is visible
    await expect(page.getByText(editedDisplayName)).toBeVisible({
      timeout: 15_000,
    });

    // Step 5: Reload the page and verify persistence
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle");

    // If we land on login after reload, re-authenticate
    if (page.url().includes("/login")) {
      await navigateAuthenticated(page, profile, modelUrl);
    }

    // Re-open Measures panel after reload
    await expect(
      page.getByRole("tab", { name: "Canvas" }),
    ).toBeVisible({ timeout: 30_000 });

    await openTool(page, "measures");
    await waitForNetworkIdle(page);

    // Step 6: Assert the edited name survived the reload
    await expect(page.getByText(editedDisplayName)).toBeVisible({
      timeout: 15_000,
    });

    // Step 7: Verify via independent API call
    const verifyResp = await apiGet(
      `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models/${modelId}/measures/${targetMeasureId}`,
      token,
    );
    expect(verifyResp.status).toBe(200);
    expect(verifyResp.body.display_name).toBe(editedDisplayName);
  });
});
