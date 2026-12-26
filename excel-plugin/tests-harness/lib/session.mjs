/**
 * Sign in against a real Tessallite server and open a workbook's session the
 * way the task pane does, with no pane interaction at all. See
 * `docs/architecture/architecture_excel-plugin-test-harness.md`.
 *
 * Credentials come from the environment only. Nothing here is committed.
 */

async function json(url, { token, method = 'GET', body } = {}) {
  const res = await fetch(url, {
    method,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`${method} ${url} -> ${res.status}: ${text.slice(0, 300)}`);
  }
  return text ? JSON.parse(text) : null;
}

export async function login({ serverUrl, tenant, email, password }) {
  const res = await json(`${serverUrl}/api/v1/auth/login`, {
    method: 'POST',
    body: { tenant_id: tenant, email, password },
  });
  if (!res?.access_token) throw new Error('Login returned no access_token.');
  return res.access_token;
}

function pick(list, key) {
  return Array.isArray(list) ? list : (list?.items ?? []);
}

/** Resolve the configured pair shared by both add-in harnesses. */
export async function resolveModelContext({ serverUrl, token, config }) {
  const projects = pick(await json(`${serverUrl}/api/v1/projects`, { token }));
  const project = projects.find(p => p.slug === config.project || p.name === config.project);
  if (!project) {
    throw new Error(`Project "${config.project}" not found. Available: ${projects.map(p => p.slug).join(', ')}`);
  }

  const models = pick(await json(`${serverUrl}/api/v1/projects/${project.id}/models`, { token }));
  const find = (want) => models.find(m => m.slug === want || m.name === want);
  const model = find(config.model);
  if (!model) {
    throw new Error(`Model "${config.model}" not found. Available: ${models.map(m => m.slug).join(', ')}`);
  }
  return { project, model, models };
}

export async function resolveNamedSet({ base, token, name }) {
  const namedSets = pick(await json(`${base}/named-sets?deployed_only=true`, { token }));
  const namedSet = namedSets.find(n => n.name === name || n.display_name === name);
  if (!namedSet) {
    throw new Error(`Named set "${name}" not found. Available: ${namedSets.map(n => n.name).join(', ')}`);
  }
  return namedSet;
}

/** Resolve the configured fixtures for the full functions harness. */
export async function resolveContext({ serverUrl, token, config }) {
  const { project, model, models } = await resolveModelContext({ serverUrl, token, config });
  const wrongModel = models.find(m => m.slug === config.wrongModel || m.name === config.wrongModel);
  if (!wrongModel) {
    throw new Error(`Wrong-model fixture "${config.wrongModel}" not found; the fail-closed check needs a second model.`);
  }

  const base = `${serverUrl}/api/v1/projects/${project.id}/models/${model.id}`;
  const kpis = pick(await json(`${base}/kpis?deployed_only=true`, { token }));
  const kpi = kpis.find(k => k.name === config.kpi || k.display_name === config.kpi);
  if (!kpi) {
    throw new Error(`KPI "${config.kpi}" not found. Available: ${kpis.map(k => k.name).join(', ')}`);
  }

  const namedSet = await resolveNamedSet({ base, token, name: config.namedSet });

  // Optional: the persona the `deployed_only` / `persona_id` scoping check
  // switches to. Absent is not an error — the check then reports that scoping
  // was not exercised rather than passing vacuously.
  let persona = null;
  if (config.persona) {
    const personas = pick(await json(`${base}/personas?deployed_only=true`, { token }));
    persona = personas.find(p => p.name === config.persona || p.display_name === config.persona) ?? null;
  }

  return { project, model, wrongModel, kpi, namedSet, persona };
}

/** The scope a signed-in pane gives its workbook's formulas. */
export function workbookScope({ serverUrl, tenant, email, project, model, personaId = null }) {
  return {
    profile: {
      id: 'harness', name: 'harness', serverUrl, tenantId: tenant, email, createdAt: new Date().toISOString(),
    },
    modelContext: { projectId: project.id, modelId: model.id, modelSlug: model.slug, modelName: model.name },
    personaId, factGroupId: null, deployedVersionId: null,
  };
}

/** What a signed-in pane stores for a workbook. Keys are those of `src/utils/storage.ts`. */
export function storedSession(workbookId, token, scope) {
  return {
    tessallite_jwt: token,
    tessallite_session_profile: JSON.stringify(scope.profile),
    tessallite_scope_workbook: workbookId,
    [`tessallite_workbook_scope:${workbookId}`]: JSON.stringify(scope),
  };
}

/**
 * Query `/api/v1/plugin/execute` directly, so a harness assertion can compare
 * what the runtime handed a cell against the raw server payload (and show that
 * the server really does serialise measures as strings).
 */
export async function rawExecute({ serverUrl, token, projectId, modelId, measures, dimensions, filters }) {
  return json(`${serverUrl}/api/v1/plugin/execute`, {
    token,
    method: 'POST',
    body: {
      project_id: projectId,
      model_id: modelId,
      measures,
      dimensions,
      filters,
    },
  });
}
