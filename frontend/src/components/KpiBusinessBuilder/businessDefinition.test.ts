import { describe, it, expect } from "vitest";
import type { BusinessBuilderForm } from "./businessDefinition";
import { createDefaultForm, formToDefinition, definitionToForm } from "./businessDefinition";

describe("business definition serialization", () => {
  it("createDefaultForm returns empty form with single_measure type", () => {
    const form = createDefaultForm();
    expect(form.name).toBe("");
    expect(form.formula.type).toBe("single_measure");
    expect(form.filters).toEqual([]);
    expect(form.target).toBeNull();
    expect(form.direction).toBe("higher_is_better");
  });

  it("formToDefinition omits empty optional sections", () => {
    const form = createDefaultForm();
    const defn = formToDefinition(form);
    expect(defn.builder).toBe("business_kpi");
    expect(defn.version).toBe(1);
    expect(defn.filters).toBeUndefined();
    expect(defn.time_window).toBeUndefined();
    expect(defn.target).toBeUndefined();
  });

  it("formToDefinition includes time_window when preset is set", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      timeWindow: { preset: "this_month" },
    };
    const defn = formToDefinition(form);
    expect(defn.time_window).toEqual({ preset: "this_month" });
  });

  it("definitionToForm round-trips formToDefinition", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      formula: { type: "ratio", numerator_measure_id: "m1", denominator_measure_id: "m2" },
      timeWindow: { preset: "last_30_days" },
      filters: [{ dimension_id: "d1", operator: "eq", values: ["US"] }],
      direction: "lower_is_better",
    };
    const defn = formToDefinition(form);
    const restored = definitionToForm(defn);
    expect(restored.formula.type).toBe("ratio");
    expect(restored.formula.numerator_measure_id).toBe("m1");
    expect(restored.timeWindow.preset).toBe("last_30_days");
    expect(restored.filters).toHaveLength(1);
    expect(restored.direction).toBe("lower_is_better");
  });

  it("time window serializes preset correctly in definition", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      timeWindow: { preset: "last_90_days", dimension_id: "d2" },
    };
    const defn = formToDefinition(form);
    expect(defn.time_window?.preset).toBe("last_90_days");
    expect(defn.time_window?.dimension_id).toBe("d2");
  });

  it("time_calculation serializes into formula", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      formula: {
        type: "single_measure",
        measure_id: "m1",
        aggregation: "sum",
        time_calculation: { type: "trailing_sum", periods: 6, grain: "month" },
      },
    };
    const defn = formToDefinition(form);
    expect(defn.formula.time_calculation?.type).toBe("trailing_sum");
    expect(defn.formula.time_calculation?.periods).toBe(6);
    expect(defn.formula.time_calculation?.grain).toBe("month");
  });

  it("round-trips time_calculation through definitionToForm", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      formula: {
        type: "ratio",
        numerator_measure_id: "m1",
        denominator_measure_id: "m2",
        time_calculation: { type: "yoy_growth_pct" },
      },
    };
    const defn = formToDefinition(form);
    const restored = definitionToForm(defn);
    expect(restored.formula.time_calculation?.type).toBe("yoy_growth_pct");
  });

  it("filter serialization round-trips through form/definition", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      filters: [
        { dimension_id: "d1", operator: "in", values: ["US", "UK", "DE"] },
        { dimension_id: "d2", operator: "between", values: ["2026-01-01", "2026-06-01"] },
      ],
    };
    const defn = formToDefinition(form);
    expect(defn.filters).toHaveLength(2);
    expect(defn.filters![0].operator).toBe("in");
    expect(defn.filters![0].values).toEqual(["US", "UK", "DE"]);
    expect(defn.filters![1].operator).toBe("between");

    const restored = definitionToForm(defn);
    expect(restored.filters).toHaveLength(2);
  });

  it("parameter mode fields serialized into filter", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      filters: [
        {
          dimension_id: "d1",
          operator: "eq",
          values: [],
          mode: "parameter",
          parameter_name: "region_param",
          default_value: "US",
        },
      ],
    };
    const defn = formToDefinition(form);
    expect(defn.filters![0].mode).toBe("parameter");
    expect(defn.filters![0].parameter_name).toBe("region_param");
    expect(defn.filters![0].default_value).toBe("US");
  });

  it("relative mode fields serialized into filter", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      filters: [
        {
          dimension_id: "d2",
          operator: "between",
          mode: "relative",
          values: ["last_30_days"],
        },
      ],
    };
    const defn = formToDefinition(form);
    expect(defn.filters![0].mode).toBe("relative");
    expect(defn.filters![0].values).toEqual(["last_30_days"]);
  });

  it("relative filter round-trips through form/definition", () => {
    const form: BusinessBuilderForm = {
      ...createDefaultForm(),
      filters: [
        {
          dimension_id: "d2",
          operator: "between",
          mode: "relative",
          values: ["last_month"],
        },
      ],
    };
    const defn = formToDefinition(form);
    const restored = definitionToForm(defn);
    expect(restored.filters[0].mode).toBe("relative");
    expect(restored.filters[0].values).toEqual(["last_month"]);
  });
});
