/**
 * The three measure properties in TypeScript, run against the one truth
 * table the Python predicates run (`shared/schemas/measure_kinds_cases.json`).
 * A change to either language that disagrees with the table fails here or in
 * `tessallite/tests/unit/test_measure_kinds.py`.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  DERIVATION_CALCULATED,
  DERIVATION_COMPOSITE,
  DERIVATION_PLAIN,
  MEASURE_TYPES,
  isCalculatedMeasure,
  isCompositeMeasure,
  isDerivedMeasure,
  isPlainPhysicalStandardMeasure,
  isTimeVariantMeasure,
  isUdaBackedMeasure,
  type MeasureKindFields,
} from "@tessallite/shared-ui/utils/measureKind";

type Expect = {
  is_calculated: boolean;
  is_composite: boolean;
  is_derived: boolean;
  is_uda_backed: boolean;
  is_time_variant: boolean;
  is_plain_physical_standard: boolean;
};

const table = JSON.parse(
  readFileSync(
    resolve(__dirname, "../../../shared/schemas/measure_kinds_cases.json"),
    "utf8",
  ),
) as {
  derivation_tokens: Record<string, string>;
  predicate_cases: { case: string; measure: MeasureKindFields; expect: Expect }[];
};

describe("measure kinds: the shared truth table", () => {
  it("declares the same derivation tokens", () => {
    expect({
      plain: DERIVATION_PLAIN,
      calculated: DERIVATION_CALCULATED,
      composite: DERIVATION_COMPOSITE,
    }).toEqual(table.derivation_tokens);
    expect([...MEASURE_TYPES].sort()).toEqual(
      Object.values(table.derivation_tokens).sort(),
    );
  });

  it.each(table.predicate_cases.map((c) => [c.case, c] as const))(
    "%s",
    (_name, c) => {
      const answers: Expect = {
        is_calculated: isCalculatedMeasure(c.measure),
        is_composite: isCompositeMeasure(c.measure),
        is_derived: isDerivedMeasure(c.measure),
        is_uda_backed: isUdaBackedMeasure(c.measure),
        is_time_variant: isTimeVariantMeasure(c.measure),
        is_plain_physical_standard: isPlainPhysicalStandardMeasure(c.measure),
      };
      expect(answers).toEqual(c.expect);
    },
  );
});
