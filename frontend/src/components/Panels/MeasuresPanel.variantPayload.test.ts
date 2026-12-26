/**
 * Bug-11016: a time variant has no calendar and no hierarchy of its own.
 *
 * The measure drawer used to copy the base measure's calendar alias and
 * hierarchy into every new variant and offered both as controls. A time
 * comparison follows the hierarchy on the report, and a calendar type is a
 * property of the date hierarchy, so the drawer sends neither.
 */
import { describe, expect, it } from "vitest";
import type { Measure } from "../../api/types";
import { variantPayload } from "./MeasuresPanel";

const base = {
  id: "m-1",
  name: "revenue",
  display_name: "Revenue",
  measure_type: "standard",
  default_agg: "sum",
  data_type: "numeric",
  format: null,
  is_additive: true,
  source_table_id: "t-1",
  source_column_name: "amount",
  // Pins saved on the base measure by an earlier version of the drawer.
  calendar_model_table_id: "cal-1",
  hierarchy_id: "h-1",
} as unknown as Measure;

describe("variantPayload", () => {
  it("keeps the calculation on the referenced base", () => {
    const payload = variantPayload({
      ...base, measure_type: "calculated", expression: 'measure("Revenue") * 2',
      calc_agg_mode: "expression_as_written",
    }, { kind: "prior_year", n: null });
    expect(payload.measure_type).toBe("standard");
    expect(payload.variant_of_measure_id).toBe(base.id);
    expect(payload.expression).toBeUndefined();
    expect(payload.calc_agg_mode).toBeUndefined();
  });

  it("names the base measure and the kind, and no calendar or hierarchy", () => {
    const payload = variantPayload(base, { kind: "prior_year", n: null }, "Prior Year");
    expect(payload.variant_of_measure_id).toBe("m-1");
    expect(payload.variant_kind).toBe("prior_year");
    expect(payload.name).toBe("revenue_prior_year");
    expect(payload.display_name).toBe("Revenue (Prior Year)");
    expect(payload).not.toHaveProperty("calendar_model_table_id");
    expect(payload).not.toHaveProperty("hierarchy_id");
    // The date comes from the base measure on the server.
    expect(payload).not.toHaveProperty("date_dimension_column_id");
  });
});
