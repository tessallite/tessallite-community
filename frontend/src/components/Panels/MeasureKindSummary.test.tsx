import { describe, expect, it } from "vitest";
import { measureKindLabelKeys } from "./MeasureKindSummary";

describe("measure drawer: the three properties are shown separately (Bug-10968)", () => {
  it.each([
    [
      "physical, standard, plain",
      { measure_type: "standard" },
      ["measureKind.backing.physical", "measureKind.time.standard", "measureKind.derivation.plain"],
    ],
    [
      "user-defined attribute, standard, plain",
      { measure_type: "standard", user_defined_attribute_id: "uda-1" },
      ["measureKind.backing.uda", "measureKind.time.standard", "measureKind.derivation.plain"],
    ],
    [
      "physical time variant",
      { measure_type: "standard", variant_kind: "ytd", variant_of_measure_id: "m-base" },
      ["measureKind.backing.physical", "measureKind.time.variant", "measureKind.derivation.plain"],
    ],
    [
      "user-defined attribute time variant",
      { measure_type: "standard", user_defined_attribute_id: "uda-1", variant_kind: "ytd" },
      ["measureKind.backing.uda", "measureKind.time.variant", "measureKind.derivation.plain"],
    ],
    [
      "calculated",
      { measure_type: "calculated" },
      ["measureKind.backing.derived", "measureKind.time.standard", "measureKind.derivation.calculated"],
    ],
    [
      "composite",
      { measure_type: "composite" },
      ["measureKind.backing.derived", "measureKind.time.standard", "measureKind.derivation.composite"],
    ],
  ])("%s", (_name, measure, [backing, time, derivation]) => {
    expect(measureKindLabelKeys(measure)).toEqual({ backing, time, derivation });
  });
});
