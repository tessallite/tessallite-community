import { buildXmlaCatalogName, buildXmlaEndpointUrl } from './excelFormulas';
import type { WorkingScope } from '../types/tessallite';

/**
 * Every native CUBE formula names the one workbook connection "Tessallite",
 * and that connection serves the model, persona and fact group of the XMLA
 * address and catalog it was created with. Office.js cannot read Excel's native
 * connections, so the add-in cannot see which address that is. The workbook
 * instead records, in its own settings, the address and catalog the user
 * confirmed in the connection wizard, and the wizard withdraws that record
 * before it shows the steps that change the connection. A native insert or a
 * CUBE drill goes ahead only when that record is the pane's current address
 * and catalog, so a formula never shows another scope's number as the
 * selected one. The record is the user's declaration, not a check of Excel.
 */
export interface NativeConnectionTarget {
  endpoint: string;
  catalog: string;
}

export type NativeConnectionCheck =
  | { kind: 'matches' }
  | { kind: 'not_recorded' }
  | { kind: 'other_scope'; recorded: NativeConnectionTarget };

const NATIVE_CONNECTION_SETTING = 'tessallite_native_connection';

/**
 * The XMLA endpoint lives on the gateway, which may differ from the frontend
 * the add-in signed in to. Prefer the same public base as the ODC file.
 * Older builds supply only the general gateway. With neither configured,
 * the sign-in server proxies XMLA.
 */
export function xmlaGatewayBase(serverUrl: string): string {
  const gateway = import.meta.env.VITE_GATEWAY_XMLA_PUBLIC_URL?.trim()
    || import.meta.env.VITE_GATEWAY_URL?.trim();
  return (gateway || serverUrl).replace(/\/$/, '');
}

export function nativeConnectionTarget(
  serverUrl: string,
  catalog: string,
  scope?: Parameters<typeof buildXmlaEndpointUrl>[1],
): NativeConnectionTarget {
  return { endpoint: buildXmlaEndpointUrl(xmlaGatewayBase(serverUrl), scope), catalog };
}

export interface PaneSelection {
  serverUrl: string;
  tenantSlug: string;
  projectSlug: string;
  modelSlug: string;
  personaSlug?: string | null;
  modelId: string;
  personaId?: string | null;
  scope?: WorkingScope;
}

/**
 * The connection a native CUBE formula needs to show the pane's current
 * selection. F-025-07 / Bug-11579: the catalog is the gateway's qualified
 * name `tenant__project__model` (+ `__persona`), never the model UUID.
 * The qualified catalog alone identifies the model, so the model's default
 * scope uses the plain gateway address, exactly as the model's Office Data
 * Connection file (model-service api/odc.py) creates it. Only an explicitly
 * selected persona or fact group travels in the server address, with the
 * model it belongs to.
 */
export function paneNativeConnection(pane: PaneSelection): {
  target: NativeConnectionTarget;
  scope: Parameters<typeof buildXmlaEndpointUrl>[1];
} {
  const catalog = buildXmlaCatalogName(pane.tenantSlug, pane.projectSlug, pane.modelSlug, pane.personaSlug);
  const explicit = !!(pane.personaId || pane.scope?.factGroupId
    || Object.keys(pane.scope?.modelPersonas ?? {}).length || Object.keys(pane.scope?.modelFactGroups ?? {}).length);
  const scope = pane.scope && explicit ? { modelId: pane.modelId, personaId: pane.personaId, ...pane.scope } : undefined;
  return { target: nativeConnectionTarget(pane.serverUrl, catalog, scope), scope };
}

function workbookSettings(): Office.Settings | null {
  if (typeof Office === 'undefined') return null;
  return Office.context?.document?.settings ?? null;
}

// A confirmation is usable only once the workbook has saved it. Office keeps
// settings.set and settings.remove in memory until saveAsync persists them, so
// while a change is pending, or after a save failed (the document may then
// still hold what memory no longer does), nothing counts as recorded. Changes
// run one after another, so the last one asked for is the one the workbook
// ends up holding.
let pendingChanges = 0;
let unsettled = false;
let queue: Promise<unknown> = Promise.resolve();

export function readNativeConnection(): NativeConnectionTarget | null {
  if (pendingChanges > 0 || unsettled) return null;
  try {
    const value = workbookSettings()?.get(NATIVE_CONNECTION_SETTING) as Partial<NativeConnectionTarget> | null | undefined;
    if (value && typeof value.endpoint === 'string' && typeof value.catalog === 'string') {
      return { endpoint: value.endpoint, catalog: value.catalog };
    }
  } catch {
    // An unreadable record is no record: the insert asks for the connection.
  }
  return null;
}

function saveSettings(settings: Office.Settings): Promise<boolean> {
  return new Promise<boolean>(resolve => {
    settings.saveAsync(result => resolve(String(result?.status) === 'succeeded'));
  });
}

function change(apply: (settings: Office.Settings) => Promise<boolean>, withoutSettings: boolean): Promise<boolean> {
  const settings = workbookSettings();
  if (!settings) return Promise.resolve(withoutSettings);
  pendingChanges += 1;
  const run = queue.then(async () => {
    let saved = false;
    try {
      saved = await apply(settings);
    } catch {
      saved = false;
    }
    unsettled = !saved;
    return saved;
  }).finally(() => { pendingChanges -= 1; });
  queue = run.catch(() => false);
  return run;
}

async function removeAndSave(settings: Office.Settings): Promise<boolean> {
  settings.remove(NATIVE_CONNECTION_SETTING);
  return saveSettings(settings);
}

/**
 * Withdraws the workbook's confirmation before the user changes its
 * "Tessallite" connection; false when the workbook could not save the
 * withdrawal, and the change must not start. Once withdrawn, no confirmation
 * comes back unless the user confirms again, whether the change is finished,
 * abandoned or the workbook is reopened. Without workbook settings there is
 * nothing to withdraw.
 */
export function withdrawNativeConnection(): Promise<boolean> {
  return change(removeAndSave, true);
}

/**
 * Records the user's confirmation; false when the workbook could not save it.
 * A failed save leaves no record: the staged value is removed and the removal
 * saved as well.
 */
export function recordNativeConnection(target: NativeConnectionTarget): Promise<boolean> {
  return change(async settings => {
    settings.set(NATIVE_CONNECTION_SETTING, { endpoint: target.endpoint, catalog: target.catalog });
    if (await saveSettings(settings)) return true;
    await removeAndSave(settings).catch(() => false);
    return false;
  }, false);
}

export function checkNativeConnection(
  recorded: NativeConnectionTarget | null,
  target: NativeConnectionTarget,
): NativeConnectionCheck {
  if (!recorded) return { kind: 'not_recorded' };
  if (recorded.endpoint === target.endpoint && recorded.catalog === target.catalog) return { kind: 'matches' };
  return { kind: 'other_scope', recorded };
}
