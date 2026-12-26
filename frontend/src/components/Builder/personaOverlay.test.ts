import { describe, it, expect } from "vitest";
import { summarizeDefaultFilters } from "./personaOverlay";

describe("summarizeDefaultFilters (F-008-03)", () => {
  it("renders scalar, list, and operator default filters as chips", () => {
    const chips = summarizeDefaultFilters({
      "region-id": "EMEA",
      "country-id": ["FR", "DE"],
      "amount-id": { gte: 100 },
    }, [
      { id: "region-id", name: "region", display_name: "" },
      { id: "country-id", name: "country", display_name: "" },
      { id: "amount-id", name: "amount", display_name: "" },
    ]);
    expect(chips).toContain("region = EMEA");
    expect(chips).toContain("country in [FR, DE]");
    expect(chips).toContain("amount gte 100");
  });

  it("skips @-prefixed parameter overrides and handles empty input", () => {
    expect(summarizeDefaultFilters({ "@param": "x", "year-id": 2026 }, [
      { id: "year-id", name: "year", display_name: "" },
    ])).toEqual([
      "year = 2026",
    ]);
    expect(summarizeDefaultFilters(null, [])).toEqual([]);
    expect(summarizeDefaultFilters(undefined, [])).toEqual([]);
  });
});
