import { describe, expect, it } from "vitest";
import en from "../../i18n/en/explorer.json";
import { routeSkipReasons } from "./routeSkipReasons";

const t = (key: string) => (en as Record<string, string>)[key] ?? key;

function trace(data: Record<string, unknown>) {
  return { steps: [{ stage: "router", title: "Router", detail: "", data }] } as never;
}

describe("routeSkipReasons (Bug-6972)", () => {
  it("translates the router's aggregate and pocket skip tokens, once each", () => {
    const out = routeSkipReasons(
      trace({ aggregate_skipped_reasons: ["grain_missing", "grain_missing"], pocket_skipped_reason: "join_population_mismatch" }),
      t,
    );
    expect(out.aggregate).toEqual(["Not available at this level of detail"]);
    expect(out.pocket).toEqual(["Table links could change the rows"]);
  });

  it("shows an unknown token as sent instead of hiding it", () => {
    expect(routeSkipReasons(trace({ pocket_skipped_reason: "new_router_reason" }), t).pocket).toEqual(["new_router_reason"]);
  });

  it("returns nothing when the router recorded no skips", () => {
    expect(routeSkipReasons(trace({ route_type: "source" }), t)).toEqual({ aggregate: [], pocket: [] });
    expect(routeSkipReasons(null, t)).toEqual({ aggregate: [], pocket: [] });
  });
});
