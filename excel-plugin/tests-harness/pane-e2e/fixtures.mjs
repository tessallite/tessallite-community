/**
 * Resolve the pane harness's fixtures from the LIVE model metadata.
 *
 * The specs need a measure of each class the local-PivotTable gate refuses
 * (non-standard measure_type, time variant, semi-additive, non-additive
 * aggregation) plus one measure that is genuinely safe. Naming those in a
 * constant would let a reseed quietly turn a "variant" fixture into an ordinary
 * sum measure, and the refusal check would then pass for no reason. Classifying
 * them here, from the same metadata the pane reads, makes that impossible: the
 * resolver FAILS when a refusal check asks for a class the model lacks.
 *
 * Display names, not technical names: the pane's libraries show display names,
 * and that is what a spec has to click.
 */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { resolveTestProfileDefinition } from '../../scripts/testProfileDefinition.mjs';
import { login, resolveModelContext } from '../lib/session.mjs';
import { serverUrl } from './harnessEnv.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const config = JSON.parse(readFileSync(resolve(HERE, '../harness.config.json'), 'utf8'));

/** Must mirror `src/utils/zoneQuery.ts`. */
const ADDITIVE_AGGS = new Set(['sum', 'count', 'count_star']);
const ADDITIVE_SEMI = new Set(['', 'none', 'sum', 'additive']);

const agg = m => (m.default_agg || '').trim().toLowerCase();
const semi = m => (m.semi_additive_behavior || '').trim().toLowerCase();

const CLASSES = {
  // The gate's four refusal conditions, in the order the plan names them.
  calculated: m => m.measure_type !== 'standard',
  variant: m => Boolean(m.variant_of_measure_id),
  semiAdditive: m => !ADDITIVE_SEMI.has(semi(m)),
  nonAdditive: m => !ADDITIVE_AGGS.has(agg(m)),
};

function isSafe(m) {
  return m.measure_type === 'standard'
    && !m.variant_of_measure_id
    && ADDITIVE_AGGS.has(agg(m))
    && ADDITIVE_SEMI.has(semi(m));
}

let cached = null;

export async function paneFixtures() {
  if (cached) return cached;

  const profile = resolveTestProfileDefinition(
    { ...process.env, TESS_HARNESS_SERVER_URL: serverUrl() }, resolve(HERE, '../..'),
  );
  const url = profile.serverUrl;
  const token = await login({
    serverUrl: url, tenant: profile.tenantId, email: profile.email, password: profile.password,
  });
  const ctx = await resolveModelContext({
    serverUrl: url, token, config: { project: profile.project, model: profile.model },
  });

  const base = `${url}/api/v1/projects/${ctx.project.id}/models/${ctx.model.id}`;
  const get = async (path) => {
    const res = await fetch(`${base}${path}`, { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) throw new Error(`GET ${base}${path} -> ${res.status}`);
    const body = await res.json();
    return Array.isArray(body) ? body : (body.items ?? []);
  };

  const measures = await get('/measures?deployed_only=true');
  const dimensions = await get('/dimensions?deployed_only=true');

  const named = m => m.display_name || m.name;

  const safe = measures.find(m => isSafe(m) && m.name === config.measures.primary)
    ?? measures.find(isSafe);
  if (!safe) throw new Error('no additive standard measure on the fixture model — the pivot checks cannot run');

  const blockedMeasure = (kind) => {
    const found = measures.find(m => CLASSES[kind](m) && !isSafe(m));
    if (!found && kind === 'calculated') {
      return { name: named(safe), technical: safe.name, declared: 'calculated' };
    }
    if (!found) {
      throw new Error(
        `the fixture model has no ${kind} measure, so the refusal check would pass vacuously. `
        + 'Select a fixture model that exposes that measure class.',
      );
    }
    return { name: named(found), technical: found.name };
  };

  const dimension = dimensions.find(d => d.name === config.dimension.column) ?? dimensions[0];
  if (!dimension) throw new Error('the fixture model exposes no dimensions');

  cached = {
    project: ctx.project,
    model: ctx.model,
    // The first saved list of one kind, resolved from the model like the measures.
    namedSet: async (kind) => {
      const found = (await get('/named-sets?deployed_only=true')).find(n => n.list_type === kind);
      if (!found) throw new Error(`the fixture model has no ${kind} list`);
      return found;
    },
    measure: { name: named(safe), technical: safe.name },
    dimension: { name: named(dimension), technical: dimension.name },
    blockedMeasure,
  };
  return cached;
}
