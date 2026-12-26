import { describe, it, expect } from "vitest";
import {
  ROUTE_STYLE,
  routeLabel,
  routeReason,
  routeStyle,
} from "@tessallite/shared-ui/utils/routePresentation";
import sharedChat from "../i18n/en/shared-chat.json";

// Every surface (pivot, SQL panel, drill panels, Diagnostics, shared chat)
// presents the router's route_type through this one helper.
const messages = sharedChat as Record<string, string>;
const t = (key: string, vars?: Record<string, string | number>): string =>
  (messages[key] ?? key).replace(/\{\{(\w+)\}\}/g, (_, k) => String(vars?.[k] ?? ""));

describe("route presentation", () => {
  it.each([
    ["source", "Source"],
    ["raw", "Source"],
    ["aggregate", "Aggregate"],
    ["pocket", "Pocket"],
    ["named_query", "Named query"],
    ["composite", "Combined queries"],
    ["kpi_metadata", "KPI definitions"],
    ["introspect", "Model definitions"],
    ["discover_members", "Dimension values"],
  ])("labels %s", (route, label) => {
    expect(routeLabel(route, t)).toBe(label);
  });

  it("gives named queries and composites their own style, never the source style", () => {
    expect(routeStyle("named_query")).not.toEqual(ROUTE_STYLE.source);
    expect(routeStyle("composite")).not.toEqual(ROUTE_STYLE.source);
    expect(routeStyle("named_query")).not.toEqual(routeStyle("composite"));
  });

  it("shows an unknown route as sent, in the neutral style", () => {
    expect(routeLabel("mystery", t)).toBe("mystery");
    expect(routeStyle("mystery")).toEqual(ROUTE_STYLE.unknown);
    expect(routeStyle(undefined)).toEqual(ROUTE_STYLE.unknown);
  });

  it("uses the router reason when supplied and the translated summary otherwise", () => {
    expect(routeReason("aggregate", "Matched agg_sales_monthly", t)).toBe(
      "Matched agg_sales_monthly",
    );
    expect(routeReason("named_query", undefined, t)).toBe(
      "Answered from a materialised Named Query table.",
    );
  });

  it("separates a cached answer from its source origin", () => {
    const reason = "No active aggregate covers the requested grain and measures";
    expect(routeLabel("source", t, "cache_hit")).toBe("Result cache (original route: Source)");
    expect(routeReason("source", reason, t, "cache_hit")).toBe(
      `Served from the result cache. Original routing reason: ${reason}`,
    );
    expect(routeReason("source", reason, t, null)).toBe(reason);
  });

  it("discloses cached parts of a newly combined answer without calling it a cache hit", () => {
    const reason = "side-by-side governed grand totals";
    expect(routeLabel("composite", t, null, true)).toBe("Combined queries (some parts from the result cache)");
    expect(routeReason("composite", reason, t, null, true)).toBe(
      `${reason} Some parts were served from the result cache.`,
    );
    expect(routeReason("composite", null, t, undefined, true)).toBe(
      "Combined results from independently governed queries. Some parts were served from the result cache.",
    );
    expect(routeLabel("composite", t, null, false)).toBe("Combined queries");
  });

  it("allows a single model to supply all parts of a combined answer", () => {
    const reason = "side-by-side governed grand totals";
    expect(routeReason("composite", reason, t)).toBe(reason);
    expect(routeReason("composite", null, t)).toBe("Combined results from independently governed queries.");
  });

  it("falls back to the raw reason, then the route name, for an unknown route", () => {
    expect(routeReason("custom", "some reason", t)).toBe("some reason");
    expect(routeReason("custom", undefined, t)).toBe("Route type: custom");
  });
});
