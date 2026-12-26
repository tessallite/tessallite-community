import { describe, expect, it } from "vitest";
import { isOlderThanModelData } from "./modelDataFreshness";

describe("isOlderThanModelData", () => {
  const model = "2026-09-22T12:00:00+00:00";

  it("flags an object refreshed before the model data date", () => {
    expect(isOlderThanModelData("2026-09-21T12:00:00+00:00", model)).toBe(true);
  });

  it("does not flag an object refreshed at or after the model data date", () => {
    expect(isOlderThanModelData(model, model)).toBe(false);
    expect(isOlderThanModelData("2026-09-23T00:00:00Z", model)).toBe(false);
  });

  it("never flags when either date is unknown or unreadable", () => {
    expect(isOlderThanModelData(null, model)).toBe(false);
    expect(isOlderThanModelData("2026-09-21T12:00:00Z", null)).toBe(false);
    expect(isOlderThanModelData("not a date", model)).toBe(false);
  });
});
