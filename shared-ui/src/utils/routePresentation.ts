/**
 * One presentation of the query router's ``route_type`` for every surface:
 * pivot, SQL panel, drill panels, Diagnostics and the shared chat.
 *
 * The router emits route tokens; this module turns them into a label key, a
 * reason key and a colour so no surface keeps its own map. An unrecognised
 * token keeps its raw text and a neutral style, never the source style.
 * Label and reason texts live under ``route.*`` in the shared chat strings.
 */

export type RouteKind =
  | "aggregate"
  | "pocket"
  | "named_query"
  | "composite"
  | "source"
  | "kpi_metadata"
  | "introspect"
  | "discover_members"
  | "unknown";

const KIND_BY_ROUTE: Record<string, RouteKind> = {
  aggregate: "aggregate",
  pocket: "pocket",
  named_query: "named_query",
  composite: "composite",
  source: "source",
  kpi_metadata: "kpi_metadata",
  introspect: "introspect",
  discover_members: "discover_members",
  // A forced detail-row read runs on the source.
  raw: "source",
};

export interface RouteStyle {
  color: string;
  bgcolor: string;
}

const neutral = { color: "#616161", bgcolor: "#f5f5f5" };

export const ROUTE_STYLE: Record<RouteKind, RouteStyle> = {
  aggregate: { color: "#2e7d32", bgcolor: "#e8f5e9" },
  pocket: { color: "#7b1fa2", bgcolor: "#f3e5f5" },
  named_query: { color: "#1565c0", bgcolor: "#e3f2fd" },
  composite: { color: "#00695c", bgcolor: "#e0f2f1" },
  source: { color: "#894400", bgcolor: "#fff8e1" },
  kpi_metadata: neutral,
  introspect: neutral,
  discover_members: neutral,
  unknown: neutral,
};

type Translate = (key: string, vars?: Record<string, string | number>) => string;

export function routeKind(routeType: string | null | undefined): RouteKind {
  return routeType && Object.prototype.hasOwnProperty.call(KIND_BY_ROUTE, routeType)
    ? KIND_BY_ROUTE[routeType]! : "unknown";
}

export function routeStyle(routeType: string | null | undefined): RouteStyle {
  return ROUTE_STYLE[routeKind(routeType)];
}

/**
 * The route identifies the origin even when a cached result served this request.
 * A newly combined answer that reused cached parts is not itself a cache hit.
 */
export function routeLabel(
  routeType: string, t: Translate, cacheStatus?: string | null, cachedParts?: boolean | null,
): string {
  const kind = routeKind(routeType);
  const route = kind === "unknown" ? routeType : t(`route.${kind}`);
  if (cacheStatus === "cache_hit") return t("route.cached", { route });
  return cachedParts ? t("route.cachedParts", { route }) : route;
}

export function routeReason(
  routeType: string, reason: string | undefined | null, t: Translate, cacheStatus?: string | null,
  cachedParts?: boolean | null,
): string {
  const detail = reason?.trim();
  if (cacheStatus === "cache_hit") {
    return detail ? t("route.cachedReason", { reason: detail }) : t("citations.provenance.cached");
  }
  const kind = routeKind(routeType);
  const text = detail
    || (kind === "unknown" ? t("route.unknownReason", { route: routeType }) : t(`route.reason.${kind}`));
  return cachedParts ? t("route.cachedPartsReason", { reason: text }) : text;
}
