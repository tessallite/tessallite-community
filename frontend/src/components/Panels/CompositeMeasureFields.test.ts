import { describe, expect, it } from "vitest";
import { compositeProgramIsComplete, updateOperand } from "./CompositeMeasureFields";

describe("compositeProgramIsComplete (Lane 4)", () => {
  const sales = { id: "a", model_id: "m1", measure_id: "sales" };
  const budget = { id: "b", model_id: "m1", measure_id: "budget" };
  const variance = {
    op: "sub",
    args: [
      { ref: { operand_id: "a", measure_id: "sales" } },
      { ref: { operand_id: "b", measure_id: "budget" } },
    ],
  };

  it("accepts operands that all name a measure and an expression over them", () => {
    expect(compositeProgramIsComplete({ operands: [sales, budget], combine: variance })).toBe(true);
  });

  it("refuses a missing measure or a reference to a removed operand", () => {
    expect(compositeProgramIsComplete(null)).toBe(false);
    expect(compositeProgramIsComplete({ operands: [sales, { ...budget, measure_id: "" }], combine: variance })).toBe(false);
    expect(compositeProgramIsComplete({ operands: [sales], combine: variance })).toBe(false);
  });

  it("refuses a reference whose measure is not its operand's measure (T20-R1-08)", () => {
    const stale = { ...variance, args: [{ ref: { operand_id: "a", measure_id: "old" } }, variance.args[1]] };
    expect(compositeProgramIsComplete({ operands: [sales, budget], combine: stale })).toBe(false);
  });
});

describe("updateOperand (T20-R1-08/09)", () => {
  const program = {
    operands: [
      { id: "a", model_id: "m1", measure_id: "sales", fact_group_id: "g1" },
      { id: "b", model_id: "m2", measure_id: "budget" },
    ],
    combine: {
      op: "sub",
      args: [
        { ref: { operand_id: "a", measure_id: "sales" } },
        { ref: { operand_id: "b", measure_id: "budget" } },
      ],
    },
  };

  it("points the expression at the newly chosen measure and clears the old fact group", () => {
    const next = updateOperand(program, "a", { measure_id: "revenue" });
    expect(next.operands[0]).toEqual({ id: "a", model_id: "m1", measure_id: "revenue", fact_group_id: null });
    expect(next.combine).toEqual({
      op: "sub",
      args: [
        { ref: { operand_id: "a", measure_id: "revenue" } },
        { ref: { operand_id: "b", measure_id: "budget" } },
      ],
    });
    expect(compositeProgramIsComplete(next)).toBe(true);
  });

  it("a new model leaves the operand incomplete until a measure is chosen", () => {
    const next = updateOperand(program, "a", { model_id: "m3", measure_id: "" });
    expect(next.operands[0].fact_group_id).toBeNull();
    expect(compositeProgramIsComplete(next)).toBe(false);
  });

  it("keeps a chosen fact group when only the group changes", () => {
    const next = updateOperand(program, "b", { fact_group_id: "g2" });
    expect(next.operands[1]).toEqual({ id: "b", model_id: "m2", measure_id: "budget", fact_group_id: "g2" });
    expect(next.combine).toEqual(program.combine);
  });
});
