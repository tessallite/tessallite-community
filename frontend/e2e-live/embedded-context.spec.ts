/**
 * Actual approved-parent iframe: a completed owner response is held at the
 * browser transport while the host narrows model scope. No result is invented,
 * no shared project configuration is edited, and every owned token/conversation
 * is removed. This is browser evidence; it does not qualify native Excel/BI.
 *
 * Required environment: LIVE_EMBED_PARENT_URL, LIVE_EMBED_CLIENT_URL,
 * LIVE_EMBED_CA_CERT and LIVE_EMBED_SERVER_CERT. The ordinary live profile must
 * use Edge for LIVE_MODEL_SERVICE_URL. Traces are disabled because bootstrap
 * messages and request headers carry ephemeral credentials.
 */
import { test, expect, type Route, type APIResponse } from "@playwright/test";
import { X509Certificate, createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { connect } from "node:tls";
import { fileURLToPath } from "node:url";
import { apiDelete, apiGet, apiPost, getToken, loadProfile, resolveModelId,
  resolveProjectId } from "./helpers";

const profile = loadProfile();
const parentUrl = process.env.LIVE_EMBED_PARENT_URL;
const clientUrl = process.env.LIVE_EMBED_CLIENT_URL;
const caFile = process.env.LIVE_EMBED_CA_CERT;
const serverFile = process.env.LIVE_EMBED_SERVER_CERT;
const configured = Boolean(parentUrl && clientUrl && caFile && serverFile);
const spki = serverFile ? createHash("sha256").update(
  new X509Certificate(readFileSync(serverFile)).publicKey.export({
    type: "spki", format: "der",
  }),
).digest("base64") : "";

test.use({
  storageState: { cookies: [], origins: [] }, ignoreHTTPSErrors: false,
  trace: "off", launchOptions: {
    args: spki ? [`--ignore-certificate-errors-spki-list=${spki}`] : [],
  },
});

test("embedded scope transition discards a held old answer and supports keyboard data access", async ({ page }, info) => {
  test.skip(!configured, "requires an explicitly configured approved embed parent and trusted certificates");
  test.setTimeout(180_000);
  const parent = new URL(parentUrl!);
  const child = new URL(clientUrl!);
  expect(parent.protocol).toBe("https:");
  // Validate the exact pinned certificate against the configured CA and hostname
  // before minting credentials. The browser exception accepts only this SPKI.
  await new Promise<void>((resolve, reject) => {
    const socket = connect({ host: parent.hostname, port: Number(parent.port || 443),
      servername: parent.hostname, ca: readFileSync(caFile!), rejectUnauthorized: true }, () => {
      try {
        const peer = new X509Certificate(socket.getPeerCertificate().raw);
        expect(createHash("sha256").update(peer.publicKey.export({ type: "spki", format: "der" })).digest("base64")).toBe(spki);
        socket.end(); resolve();
      } catch (error) { socket.destroy(); reject(error); }
    });
    socket.setTimeout(10_000, () => socket.destroy(new Error("Embed parent TLS timeout")));
    socket.once("error", reject);
  });

  const evidenceRoot = new URL("../../../docs/testing/evidence/", import.meta.url);
  const native = JSON.parse(readFileSync(new URL("s5-native-list-context-2026-10-10.json", evidenceRoot), "utf8"));
  const nativePass = native.fresh_process_successors.attempts.find((a: any) =>
    a.scenario === "30-addin-01-custom-functions" && a.status === "PASS");
  const oldExpected = nativePass.native_console_observations.transaction_count.value2;
  const bq = JSON.parse(readFileSync(new URL("s9-existing-bigquery-readonly-2026-10-10.json", evidenceRoot), "utf8"));
  const sourcePass = bq.attempts.find((a: any) => a.record.passed);
  const newExpected = sourcePass.record.cases.find((c: any) => c.name === "US transaction count").native.rows[0][0];
  expect(String(oldExpected)).not.toBe(String(newExpected));

  const admin = await getToken(profile);
  const principal = JSON.parse(Buffer.from(admin.split(".")[1], "base64url").toString());
  expect(typeof principal.role).toBe("string");
  expect(principal.role).not.toBe("");
  const project = await resolveProjectId(profile, admin);
  const oldModel = await resolveModelId({ ...profile, modelSlug: "modely" }, admin, project);
  const newModel = await resolveModelId({ ...profile, modelSlug: "modell" }, admin, project);
  const edge = `${profile.modelServiceUrl}/api/v1`;
  const modelCatalogue = await apiGet(`${edge}/projects/${project}/models`, admin);
  expect(modelCatalogue.status).toBe(200);
  const oldLabel = modelCatalogue.body.find((m: any) => m.id === oldModel).display_name;
  const newLabel = modelCatalogue.body.find((m: any) => m.id === newModel).display_name;
  expect(typeof oldLabel).toBe("string"); expect(typeof newLabel).toBe("string");
  const conversationPath = `${edge}/projects/${project}/agent/conversations`;
  const subject = `${profile.runId}-embedded-context`;
  const tokens: { value: string; id: string }[] = [];
  const conversations = new Set<string>();
  const record: Record<string, unknown> = {
    parent_origin: parent.origin, child_origin: child.origin, subject,
    rls_role: principal.role,
    source_reference_files: [fileURLToPath(new URL("s5-native-list-context-2026-10-10.json", evidenceRoot)),
      fileURLToPath(new URL("s9-existing-bigquery-readonly-2026-10-10.json", evidenceRoot))],
    temporary_operator: false, project_config_writes: 0, source_writes: 0,
    passed: false, cleanup: [],
  };
  let release!: () => void;
  const delivery = new Promise<void>((resolve) => { release = resolve; });
  let held!: (value: { route: Route; response: APIResponse; body: Buffer }) => void;
  let holdFailed!: (error: unknown) => void;
  const heldResponse = new Promise<{ route: Route; response: APIResponse; body: Buffer }>((resolve, reject) => { held = resolve; holdFailed = reject; });
  let first = true;
  try {
    for (const modelIds of [[oldModel, newModel], [newModel]]) {
      const minted = await apiPost(`${edge}/auth/embed-token`, admin, {
        tenant_id: profile.tenantSlug, user_identity: subject,
        project_ids: [project], model_ids: modelIds,
        // Preserve the authenticated test caller's declared row-security
        // role. An absent subject correctly denies every modely row.
        rls: { role: principal.role },
        // Chat without the catalogue grant: the client must start from chat
        // project discovery alone.
        capabilities: ["chat", "query"], expiry_minutes: 15,
      });
      expect(minted.status).toBe(200);
      const claims = JSON.parse(Buffer.from(minted.body.token.split(".")[1], "base64url").toString());
      tokens.push({ value: minted.body.token, id: claims.jti });
      record.token_ids = tokens.map((token) => token.id);
    }
    const discovered = await apiGet(`${edge}/projects/chat`, tokens[0].value);
    expect(discovered.status).toBe(200);
    expect(discovered.body.map((p: any) => p.id)).toEqual([project]);
    expect((await apiGet(`${edge}/projects`, tokens[0].value)).status).toBe(403);
    page.on("response", async (response) => {
      if (response.url().startsWith(`${child.origin}/api/conversations`) &&
          response.request().method() === "POST" && response.status() === 201) {
        conversations.add((await response.json()).id);
      }
    });
    await page.route(`${child.origin}/api/messages/stream`, async (route) => {
      if (!first) { await route.continue(); return; }
      first = false;
      let response: APIResponse;
      let body: Buffer;
      try {
        response = await route.fetch({ timeout: 120_000 });
        body = await response.body();
        held({ route, response, body });
      } catch (error) { holdFailed(error); await route.abort(); return; }
      await delivery;
      try { await route.fulfill({ response, body }); record.old_delivery = "delivered"; }
      catch (error) { record.old_delivery = "transport cancelled"; record.delivery_error = String(error); }
    });
    await page.goto(parent.href);
    await page.setContent('<iframe title="Tessallite embedded report" style="width:100%;height:900px;border:0"></iframe>');
    await page.evaluate(({ token, origin, url }) => {
      const frame = document.querySelector("iframe")!;
      window.addEventListener("message", (event) => {
        if (event.source === frame.contentWindow && event.origin === origin && event.data?.type === "tessallite:ready") {
          frame.contentWindow!.postMessage({ type: "tessallite:bootstrap-token", token }, origin);
        }
      });
      frame.src = url;
    }, { token: tokens[0].value, origin: child.origin, url: child.href });
    const frame = page.frameLocator("iframe");
    const input = frame.getByRole("textbox", { name: "Message input" });
    await expect(input).toBeVisible();
    const picker = frame.getByRole("button", { name: "Select model", exact: true });
    await picker.focus(); await page.keyboard.press("Enter");
    const oldChoice = frame.getByRole("menuitem", { name: oldLabel, exact: true });
    await oldChoice.focus({ timeout: 30_000 }); await page.keyboard.press("Enter");
    const oldQuestion = "What is the total transaction count in modely?";
    await input.fill(oldQuestion); await input.press("Enter");
    const old = await heldResponse;
    expect(old.response.status()).toBe(200);
    record.old_stream = old.body.toString();
    expect(old.body.toString()).toContain("event: turn.completed");
    const prior = await apiGet(conversationPath, tokens[0].value);
    expect(prior.status).toBe(200); expect(prior.body).toHaveLength(1);
    conversations.add(prior.body[0].id);
    const oldTurns = await apiGet(`${conversationPath}/${prior.body[0].id}/turns`, tokens[0].value);
    expect(oldTurns.status).toBe(200); expect(oldTurns.body).toHaveLength(1);
    record.old_turn = oldTurns.body[0];
    expect(oldTurns.body[0].status).toBe("ok");
    expect(oldTurns.body[0].query_result_rows).toBe(1);
    expect(oldTurns.body[0].query_result_sample).toHaveLength(1);
    expect(Object.values(oldTurns.body[0].query_result_sample[0]).map(String)).toEqual([String(oldExpected)]);
    // The request has a genuine completed answer, but none has reached the UI.
    await expect(frame.getByText("100,000", { exact: true })).toHaveCount(0);
    await page.evaluate(({ token, origin }) => {
      document.querySelector("iframe")!.contentWindow!.postMessage({ type: "tessallite:token", token }, origin);
    }, { token: tokens[1].value, origin: child.origin });
    await expect(frame.getByText(oldQuestion, { exact: true })).toHaveCount(0);
    release();
    await picker.focus(); await page.keyboard.press("Enter");
    await expect(frame.getByRole("menuitem", { name: oldLabel, exact: true })).toHaveCount(0);
    const currentChoice = frame.getByRole("menuitem", { name: newLabel, exact: true });
    await currentChoice.focus({ timeout: 30_000 }); await page.keyboard.press("Enter");
    await input.fill("What is the transaction count for country_code US in modell?");
    await input.press("Enter");
    const show = frame.getByRole("button", { name: "Show data (1 row)", exact: true });
    await expect(show).toBeVisible({ timeout: 120_000 });
    await show.focus(); await page.keyboard.press("Enter");
    const displayedExpected = await input.evaluate((_, value) => Number(value).toLocaleString(), newExpected);
    await expect(frame.getByRole("cell", { name: displayedExpected, exact: true })).toBeVisible();
    await expect(frame.getByText(oldQuestion, { exact: true })).toHaveCount(0);
    await expect(frame.getByText("100,000", { exact: true })).toHaveCount(0);
    const current = await apiGet(conversationPath, tokens[1].value);
    expect(current.status).toBe(200);
    const successor = current.body.find((c: any) => c.id !== prior.body[0].id);
    expect(successor).toBeTruthy(); conversations.add(successor.id);
    const turns = await apiGet(`${conversationPath}/${successor.id}/turns`, tokens[1].value);
    expect(turns.status).toBe(200); expect(turns.body).toHaveLength(1);
    record.current_turn = turns.body[0];
    expect(turns.body[0].status).toBe("ok");
    expect(turns.body[0].query_result_rows).toBe(1);
    expect(turns.body[0].query_result_sample).toHaveLength(1);
    expect(Object.values(turns.body[0].query_result_sample[0]).map(String)).toEqual([String(newExpected)]);
    record.passed = true;
    await info.attach("embedded-current-keyboard-table", { body: await page.screenshot(), contentType: "image/png" });
  } catch (error) {
    record.failure = String(error);
    throw error;
  } finally {
    release();
    const cleanupErrors: string[] = [];
    if (tokens.length) {
      const remaining = await apiGet(conversationPath, tokens[0].value);
      if (remaining.status === 200) for (const conversation of remaining.body) conversations.add(conversation.id);
      for (const id of conversations) {
        const removed = await apiDelete(`${conversationPath}/${id}`, tokens[0].value);
        const after = await apiGet(`${conversationPath}/${id}`, tokens[0].value);
        if (![204, 404].includes(removed.status) ||
            !(after.status === 404 || (after.status === 200 && after.body.deleted_at))) {
          cleanupErrors.push(`Conversation ${id}: DELETE ${removed.status}, GET ${after.status}`);
        }
      }
      for (const token of tokens) {
        const removed = await apiDelete(`${edge}/auth/embed-token/${token.id}`, admin);
        const after = await apiGet(conversationPath, token.value);
        if (removed.status !== 204 || after.status !== 401) {
          cleanupErrors.push(`Token ${token.id}: DELETE ${removed.status}, GET ${after.status}`);
        }
      }
      record.cleanup = { conversations: [...conversations], revoked_tokens: tokens.map((t) => t.id),
        verified: cleanupErrors.length === 0, errors: cleanupErrors };
    }
    await info.attach("embedded-context-evidence", { body: JSON.stringify(record, null, 2), contentType: "application/json" });
    expect(cleanupErrors).toEqual([]);
  }
});
