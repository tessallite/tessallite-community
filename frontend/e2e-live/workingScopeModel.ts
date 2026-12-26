/**
 * The disposable model of the persona and fact-group browser tests: a private
 * copy of the demo model `budget_vs_actual` with two personas, one fact group
 * per fact and four approved glossary terms. The tests edit it, so it is never
 * the shared demo model.
 */
import { apiDelete, apiGet, apiPatch, apiPost, type LiveProfile } from "./helpers";

export const SOURCE_MODEL = "budget_vs_actual";

/** The sums of the rows in deploy/Sample-db/budget-vs-actual.sql. */
export const SOURCE_TOTALS = { payments: 325, budget: 900 };

type Reply = { status: number; body: any };

function ok(reply: Reply, step: string): any {
  if (reply.status < 200 || reply.status > 299) {
    throw new Error(`${step} failed: HTTP ${reply.status} ${JSON.stringify(reply.body).slice(0, 400)}`);
  }
  return reply.body;
}

/** Delete, and confirm the reported impact when the product asks for it. */
async function deleteConfirmed(url: string, token: string): Promise<Reply> {
  const reply: Reply = await apiDelete(url, token);
  const detail = reply.body?.detail;
  if (reply.status !== 409 || detail?.code !== "IMPACT_ACKNOWLEDGEMENT_REQUIRED") return reply;
  return apiDelete(url, token, { "X-Impact-Acknowledged": detail.impact.analysis_id });
}

export interface WorkingScopeModel { projectId: string; modelId: string; slug: string }

export async function createWorkingScopeModel(
  profile: LiveProfile, token: string, projectId: string, sourceModelId: string,
): Promise<WorkingScopeModel> {
  const models = `${profile.modelServiceUrl}/api/v1/projects/${projectId}/models`;
  const preview = ok(await apiGet(`${models}/${sourceModelId}/snapshot-export`, token), "model export");
  const slug = `pfgroup_browser_${Date.now().toString(36)}`;
  const copy = ok(await apiPost(`${models}/snapshot-import`, token, {
    bundle: preview.bundle, target_project_id: projectId, target_slug: slug, target_display_name: slug,
    connection_mapping: Object.fromEntries(preview.connections_required.map((c: any) => [c.id, c.id])),
    deploy_immediately: false,
  }), "model copy");
  const created = { projectId, modelId: copy.model_id as string, slug };
  try {
    await addWorkingScopes(`${models}/${created.modelId}`, token);
  } catch (error) {
    await deleteWorkingScopeModel(profile, token, created);
    throw error;
  }
  return created;
}

async function addWorkingScopes(base: string, token: string): Promise<void> {
  const tables: any[] = ok(await apiGet(`${base}/tables/with-attributes`, token), "tables");
  const table = (alias: string): string => tables.find((row) => row.table.alias === alias).table.id;
  const measures: any[] = ok(await apiGet(`${base}/measures`, token), "measures");
  const measure = (name: string): string => measures.find((row) => row.name === name).id;

  // The groups of a fact cannot change while a calculation across them exists.
  ok(await deleteConfirmed(`${base}/measures/${measure("variance")}`, token), "removal of variance");

  const dimension = async (alias: string, column: string): Promise<string> =>
    ok(await apiPost(`${base}/dimensions`, token, {
      name: column, display_name: column, source_table_id: table(alias), source_column_name: column,
    }), `dimension ${column}`).id;
  const paymentId = await dimension("payments", "payment_id");
  const regionName = await dimension("region_dim", "region_name");

  const bind = (...aliases: string[]) => aliases.map((alias) => ({ model_table_id: table(alias) }));
  const groups: any[] = ok(await apiGet(`${base}/fact-groups`, token), "fact groups");
  const payments = groups.find((row) => row.name === "Payments");
  ok(await apiPatch(`${base}/fact-groups/${payments.id}`, token,
    { table_bindings: bind("payments", "region_dim") }), "Payments group");
  ok(await apiPost(`${base}/fact-groups`, token,
    { name: "Settlements", table_bindings: bind("settlements", "region_dim") }), "Settlements group");

  const persona = async (name: string, measureIds: string[], dimensionIds: string[]) =>
    ok(await apiPost(`${base}/personas`, token, {
      name, slug: name.toLowerCase().replace(/ /g, "_"), audience_roles: ["member"],
      included_measure_ids: measureIds, included_dimension_ids: dimensionIds,
    }), `persona ${name}`);
  await persona("Browser All", [measure("payment_amount"), measure("budget_amount")], [paymentId, regionName]);
  await persona("Browser Payments", [measure("payment_amount")], [regionName]);

  const term = async (name: string, attached: string[]) => {
    const attachments = attached.length
      ? attached.map((id) => ({ target_type: "measure", target_id: id }))
      : [{ target_type: "concept", target_id: null }];
    const entry = ok(await apiPost(`${base}/glossary`, token, {
      term: name, definition: `${name} definition`, ...attachments[0], attachments,
    }), `term ${name}`);
    ok(await apiPost(`${base}/glossary/${entry.id}/approve`, token, {}), `approval of ${name}`);
  };
  await term("Browser payment", [measure("payment_amount")]);
  await term("Browser budget", [measure("budget_amount")]);
  await term("Browser mixed", [measure("payment_amount"), measure("budget_amount")]);
  await term("Browser concept", []);

  const version = ok(await apiPost(`${base}/versions`, token, { summary: "Browser test" }), "version");
  ok(await apiPost(`${base}/deploy`, token, { version_id: version.id }), "deployment");
}

export async function deleteWorkingScopeModel(
  profile: LiveProfile, token: string, model: WorkingScopeModel,
): Promise<void> {
  const url = `${profile.modelServiceUrl}/api/v1/projects/${model.projectId}/models/${model.modelId}`;
  ok(await deleteConfirmed(url, token), `deletion of ${model.slug}`);
}
