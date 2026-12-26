/**
 * Resolve the runtime base URL for each backend service.
 *
 * Priority (highest first):
 *   1. Operator override from the `frontend.api_base_overrides` system
 *      setting, exposed via systemDefaults.
 *   2. The `VITE_*` env var baked in at build time.
 *   3. Same-origin relative path (proxied by the frontend's nginx).
 *
 * Default is same-origin: the SPA only ever talks to its own host, and
 * the embedded nginx reverse-proxies each prefix (/api, /query-router,
 * /optimizer, /scheduler) to the appropriate backend. That makes CORS
 * disappear in dev, GCP, and on-prem deployments — the same built
 * image runs everywhere.
 */

import { apiBaseOverrideFor, getSystemDefaults } from "./systemDefaults";

function resolve(
  service:
    | "model_service"
    | "query_router"
    | "optimizer"
    | "scheduler"
    | "agent_service",
  viteVar: string | undefined,
  relativePrefix: string,
): string {
  const override = apiBaseOverrideFor(service);
  if (override) return override.trim();
  const trimmedEnv = viteVar?.trim();
  if (trimmedEnv) return trimmedEnv;
  return relativePrefix;
}

// Public connection addresses handed to clients on other machines (REST, MCP,
// JDBC, XMLA). They come from configuration only: the build values that
// tessallite/.env feeds the frontend image, the operator's api_base_overrides
// and the user's own Settings overrides. The browser's address is never used:
// an administrator who opened the app through localhost or an IP would hand
// that address to another machine, and the page's scheme says nothing about
// the scheme a listener serves. Each resolver returns null when nothing is
// configured, and the caller shows a placeholder with a warning instead.

declare global {
  // Written by the nginx startup hook for a prebuilt Community image.
  var tessallitePublicEndpoints: Partial<Record<"edge" | "xmla" | "jdbcHost" | "jdbcPort" | "addin", string>> | undefined;
}

function configuredValue(value: unknown): string | null {
  const trimmed = typeof value === "string" ? value.trim() : "";
  return trimmed ? trimmed : null;
}

export function toAbsolutePublicUrl(url: string, origin: string | null): string | null {
  const trimmed = url.trim().replace(/\/+$/, "");
  if (/^https?:\/\//i.test(trimmed)) {
    return trimmed;
  }
  if (!origin) {
    return null;
  }
  const cleanOrigin = origin.trim().replace(/\/+$/, "");
  if (!trimmed) {
    return cleanOrigin;
  }
  return `${cleanOrigin}${trimmed.startsWith("/") ? trimmed : `/${trimmed}`}`;
}

// The deployment's published Edge address: the one external clients (REST,
// MCP) are told to use. VITE_MODEL_SERVICE_URL carries it into the build (the
// local stack fills it from FRONTEND_URL in tessallite/.env).
export function publicEdgeOrigin(): string | null {
  const configured = configuredValue(globalThis.tessallitePublicEndpoints?.edge)
    ?? configuredValue(import.meta.env.VITE_MODEL_SERVICE_URL);
  return configured && /^https?:\/\//i.test(configured) ? configured.replace(/\/+$/, "") : null;
}

export function publicQueryRouterBaseUrl(
  userOverride?: string | null,
  origin: string | null = publicEdgeOrigin(),
): string | null {
  const raw = configuredValue(userOverride) ?? queryRouterBaseUrl();
  return toAbsolutePublicUrl(raw, origin);
}

// The JDBC/XMLA gateway's public addresses (VITE_GATEWAY_URL,
// VITE_GATEWAY_JDBC_HOST, VITE_GATEWAY_JDBC_PORT in tessallite/.env).
export function publicGatewayHttpUrl(): string | null {
  const configured = configuredValue(globalThis.tessallitePublicEndpoints?.xmla)
    ?? configuredValue(import.meta.env.VITE_GATEWAY_URL);
  return configured ? configured.replace(/\/+$/, "") : null;
}

export function publicGatewayJdbcHost(): string | null {
  return configuredValue(globalThis.tessallitePublicEndpoints?.jdbcHost)
    ?? configuredValue(import.meta.env.VITE_GATEWAY_JDBC_HOST);
}

// A port is not an address: when it is not configured, the gateway's own
// default port (system settings) is the right answer.
export function publicGatewayJdbcPort(): string {
  return configuredValue(globalThis.tessallitePublicEndpoints?.jdbcPort)
    ?? configuredValue(import.meta.env.VITE_GATEWAY_JDBC_PORT)
    ?? getSystemDefaults()?.endpointDefaults.gateway_jdbc_port.toString() ?? "";
}

export function publicAddinUrl(): string | null {
  return configuredValue(globalThis.tessallitePublicEndpoints?.addin)
    ?? configuredValue(import.meta.env.VITE_PLUGIN_PUBLIC_URL);
}

// The configured HTTPS address of this deployment's web interface. The add-in
// address serves the same interface, so it answers when the Edge address is
// plain HTTP. An address on localhost is the build default, not an address
// another computer can open.
export function publicHttpsUrl(): string | null {
  return [publicEdgeOrigin(), publicAddinUrl()].find((address) =>
    address && /^https:\/\//i.test(address) && !/^https:\/\/(localhost|127\.|\[::1\])/i.test(address)) ?? null;
}

export function modelServiceBaseUrl(): string {
  return resolve(
    "model_service",
    import.meta.env.VITE_API_BASE_URL as string | undefined,
    "",
  );
}

export function queryRouterBaseUrl(): string {
  return resolve(
    "query_router",
    import.meta.env.VITE_QUERY_ROUTER_URL as string | undefined,
    "/query-router",
  );
}

export function optimizerBaseUrl(): string {
  return resolve(
    "optimizer",
    import.meta.env.VITE_OPTIMIZER_URL as string | undefined,
    "/optimizer",
  );
}

export function schedulerBaseUrl(): string {
  return resolve(
    "scheduler",
    import.meta.env.VITE_SCHEDULER_URL as string | undefined,
    "/scheduler",
  );
}

export function agentServiceBaseUrl(): string {
  return resolve(
    "agent_service",
    import.meta.env.VITE_AGENT_SERVICE_URL as string | undefined,
    "/agent",
  );
}
