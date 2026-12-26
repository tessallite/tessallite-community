import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { invalidateModelScopedCaches } from "./modelCacheInvalidation";

describe("invalidateModelScopedCaches (Bug-10507)", () => {
  it("marks fact groups, the fact-group assistant and conformed dimensions stale after a revert or discard", () => {
    const qc = new QueryClient();
    for (const key of ["factGroups", "factGroupAssistant", "conformedDimensions", "measures"]) {
      qc.setQueryData([key, "p1", "m1"], []);
    }
    qc.setQueryData(["factGroups", "p1", "other-model"], []);

    invalidateModelScopedCaches(qc, "p1", "m1");

    for (const key of ["factGroups", "factGroupAssistant", "conformedDimensions", "measures"]) {
      expect(qc.getQueryState([key, "p1", "m1"])?.isInvalidated, key).toBe(true);
    }
    expect(qc.getQueryState(["factGroups", "p1", "other-model"])?.isInvalidated).toBe(false);
  });
});

describe("restore and discard definition caches (Bug-13119)", () => {
  it("invalidates named queries, hierarchy lists and details, and attribute formulas only for the restored model", () => {
    const qc = new QueryClient();
    const affected = [
      ["namedQueries", "p1", "m1"],
      ["default-date-dimensions", "p1", "m1", "table-1", null],
      ["unassigned-dates-intel", "p1", "m1"],
      ["calendarCoverage", "p1", "m1", "source-1", "calendar-1"],
      ["tableAttributes", "p1", "m1", "table-1"],
      ["modelTablesWithAttributes", "p1", "m1"],
      ["hierarchiesWithLevels", "p1", "m1"],
      ["hierarchy", "p1", "m1", "h1"],
      ["hierarchyLevels", "p1", "m1", "h1"],
      ["userDefinedAttributes", "p1", "m1", "table-1"],
    ];
    for (const key of affected) qc.setQueryData(key, { definition: "draft" });
    qc.setQueryData(["namedQueries", "p1", "m2"], { definition: "other model" });

    invalidateModelScopedCaches(qc, "p1", "m1");

    for (const key of affected) expect(qc.getQueryState(key)?.isInvalidated, key.join("/")).toBe(true);
    expect(qc.getQueryState(["namedQueries", "p1", "m2"])?.isInvalidated).toBe(false);
  });

  it("refetches a mounted named-query consumer after the restored definition replaces a draft", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let serverDefinition = "draft";
    const observer = new QueryObserver(qc, {
      queryKey: ["namedQueries", "p1", "m1"],
      queryFn: async () => serverDefinition,
    });
    const unsubscribe = observer.subscribe(() => {});
    try {
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe("draft"));
      serverDefinition = "restored";

      invalidateModelScopedCaches(qc, "p1", "m1");

      await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe("restored"));
    } finally {
      unsubscribe();
    }
  });
});
