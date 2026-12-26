import { describe, expect, it } from "vitest";
import { addKpiDecimal, kpiTargetScale, multiplyKpiDecimal } from "./kpiDecimal";

describe("exact authored KPI decimals (Bug-12593)", () => {
  it.each([
    ["9007199254740993.125", "0.8", "7205759403792794.5"],
    ["9007199254740993.", "0.8", "7205759403792794.4"],
    ["-9007199254740993.125", "0.2", "-1801439850948198.625"],
    ["0.000000000125", "0.8", 1e-10],
    ["0.00000000000000000000001", 100, 1e-21],
    ["1.2345678901234567890123456789", 100, "123.45678901234567890123456789"],
  ])("multiplies %s by %s without losing digits", (value, factor, expected) => {
    expect(multiplyKpiDecimal(value, factor)).toBe(expected);
  });
  it("adds a new band boundary without rounding or string concatenation", () => {
    expect(addKpiDecimal("9007199254740993.125", 20)).toBe("9007199254741013.125");
  });
  it("uses the absolute target and the empty/zero default scale", () => {
    expect(kpiTargetScale("-9.007199254740993125e15")).toBe("9007199254740993.125");
    expect(kpiTargetScale("0")).toBe(1);
    expect(kpiTargetScale(null)).toBe(1);
  });
});
