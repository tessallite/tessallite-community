import { describe, expect, it } from "vitest";
import type { Measure } from "../../api/types";
import { compositePatchPayload, measureToPayload } from "./measureHistoryPayload";

const program = {
  operands: [{ id: "a", model_id: "m2", measure_name: "revenue" }],
  expression: "a",
} as unknown as Measure["composite_program"];

function measure(overrides: Partial<Measure>): Measure {
  return {
    id: "meas-1",
    name: "total",
    display_name: "Total",
    description: null,
    display_folder: null,
    source_column_id: null,
    source_column_name: null,
    source_table_id: null,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    measure_type: "standard",
    expression: null,
    default_agg: "sum",
    data_type: "numeric",
    format: null,
    is_additive: true,
    redundant_partner: null,
    ...overrides,
  };
}

// Fields model-service measures.py update_measure accepts for a composite.
const COMPOSITE_ALLOWED = new Set([
  "name", "display_name", "description", "display_folder", "format",
  "is_hidden",
  "measure_type", "composite_program",
]);

describe("measureToPayload (Bug-10503)", () => {
  it("carries the composite program and only the fields a composite write accepts", () => {
    const payload = measureToPayload(
      measure({ measure_type: "composite", composite_program: program }),
    );
    expect(payload.composite_program).toEqual(program);
    expect(Object.keys(payload).filter((k) => !COMPOSITE_ALLOWED.has(k))).toEqual([]);
  });

  it("keeps the full create-shaped payload for a standard measure", () => {
    const payload = measureToPayload(
      measure({ source_table_id: "t1", source_column_name: "amount" }),
    );
    expect(payload.source_table_id).toBe("t1");
    expect(payload.default_agg).toBe("sum");
    expect("composite_program" in payload).toBe(false);
  });

  /** Bug-19063. model-service refuses these keys on a calculated measure, null or not. */
  it("replays a calculated measure without source or time-variant fields", () => {
    const payload = measureToPayload(
      measure({ measure_type: "calculated", expression: "[revenue] / [orders]", calc_agg_mode: "aggregate_first" }),
    );
    expect(payload).toMatchObject({
      measure_type: "calculated", expression: "[revenue] / [orders]", calc_agg_mode: "aggregate_first", format: null,
    });
    for (const key of ["source_table_id", "source_column_name", "user_defined_attribute_id",
      "variant_kind", "variant_of_measure_id", "variant_n"]) {
      expect(payload).not.toHaveProperty(key);
    }
  });

  /** Bug-14187. Undo and redo restore the declaration independently of the aggregation. */
  it.each([false, true])("replays only the intended additivity preference (%s)", (non_additive_declared) => {
    const payload = measureToPayload(measure({ default_agg: "avg", is_additive: false, non_additive_declared }));
    expect(payload.is_additive).toBe(!non_additive_declared);
  });
});

describe("compositePatchPayload (Bug-10503)", () => {
  it("drops default_agg and other fields a composite PATCH refuses", () => {
    expect(
      compositePatchPayload({
        name: "total",
        display_name: "Total",
        measure_type: "composite",
        composite_program: program,
        default_agg: "sum",
        source_table_id: null,
      }),
    ).toEqual({
      name: "total",
      display_name: "Total",
      measure_type: "composite",
      composite_program: program,
    });
  });
});
