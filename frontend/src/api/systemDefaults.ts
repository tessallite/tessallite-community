import { isAxiosError, isCancel } from "axios";
import defaults from "./systemDefaults.json";

export const logSearchDelay = defaults.log_search_delay_ms;

/** Deployment-wide browser settings. Only a complete service response can seed the cache. */
const STORAGE_KEY = "tess.systemDefaults.v2";

export type ApiBaseOverrides = {
  model_service: string | null;
  query_router: string | null;
  optimizer: string | null;
  scheduler: string | null;
  agent_service: string | null;
};

export type BrowserDefaults = {
  llmModelSuggestions: Record<string, string[]>;
  endpointDefaults: Record<string, number>;
  apiBaseOverrides: ApiBaseOverrides;
  pivotMaxCells: number;
  pivotMaxRowDims: number;
  pivotMaxColumnDims: number;
};

function positiveInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function valid(value: Partial<BrowserDefaults> | null): value is BrowserDefaults {
  return !!value && positiveInteger(value.pivotMaxCells)
    && positiveInteger(value.pivotMaxRowDims)
    && positiveInteger(value.pivotMaxColumnDims)
    && positiveInteger(value.endpointDefaults?.gateway_http_port)
    && positiveInteger(value.endpointDefaults?.gateway_jdbc_port)
    && !!value.llmModelSuggestions && typeof value.llmModelSuggestions === "object"
    && !Array.isArray(value.llmModelSuggestions)
    && Object.values(value.llmModelSuggestions).every(
      list => Array.isArray(list) && list.every(name => typeof name === "string"),
    )
    && !!value.apiBaseOverrides && typeof value.apiBaseOverrides === "object"
    && !Array.isArray(value.apiBaseOverrides)
    && Object.values(value.apiBaseOverrides).every(url => url === null || typeof url === "string");
}

let cache: BrowserDefaults | null = null;

export function getSystemDefaults(): BrowserDefaults | null {
  if (cache) return cache;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const saved = raw && JSON.parse(raw);
    if (valid(saved)) cache = saved;
  } catch {
    // Browser storage is optional.
  }
  return cache;
}

export async function refreshSystemDefaults(
  signal?: AbortSignal,
  isCurrent?: () => boolean,
): Promise<void> {
  let data: BrowserDefaults;
  try {
    // client imports apiBase, which reads this module at startup.
    const { default: api } = await import("./client");
    if (signal?.aborted || (isCurrent && !isCurrent())) return;
    const response = await api.get<BrowserDefaults>("/api/v1/system/settings/browser-defaults", { signal });
    data = response.data;
  } catch (error) {
    // Only configuration outages are recoverable. Preserve the client's session verdict.
    if (isCancel(error) || (isAxiosError(error) && error.response?.status === 401)) throw error;
    return;
  }
  if (signal?.aborted || !valid(data)) return;
  cache = data;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
  } catch {
    // The in-memory response remains usable when storage is restricted.
  }
}

export function defaultModelNameFor(provider: string): string {
  return getSystemDefaults()?.llmModelSuggestions[provider]?.[0] ?? "";
}

export function apiBaseOverrideFor(service: keyof ApiBaseOverrides): string | null {
  return getSystemDefaults()?.apiBaseOverrides[service]?.trim() || null;
}
