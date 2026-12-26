// Fact-card column roles come from declared ids, never from names (Bug-14681, Bug-18023).
import { describe, expect, it } from "vitest";
import { segmentFactTables, segmentOf } from "./factSegmentation";

const tables = [
  { id: "sales", table_type: "fact" },
  { id: "returns", table_type: "fact" },
  { id: "store", table_type: "dim_detail" },
];

function field(table: string | null, column: string | null, uda: string | null = null) {
  return { source_table_id: table, source_column_id: column, user_defined_attribute_id: uda };
}

describe("fact-card column segmentation", () => {
  it("places a column by the ids that use it, not by a shared name", () => {
    const refs = segmentFactTables(
      tables,
      [{ left_table_id: "sales", right_table_id: "store", left_column_id: "sales.store_id", right_column_id: "store.id" }],
      [
        field("sales", "sales.revenue"),
        // A calculated measure named "revenue" reads no column of any card.
        field(null, null),
        // A measure over a user-defined attribute that shares a physical
        // column's caption marks only the attribute.
        field("sales", null, "sales.margin_uda"),
      ],
      [field("sales", "sales.region")],
      [{ levels: [{ key_attribute: { id: "returns.reason", table_id: "returns" }, attributes: [] }] } as never],
    );

    const sales = refs.get("sales")!;
    expect(segmentOf("sales.revenue", sales)).toBe("measures");
    expect(segmentOf("sales.margin_uda", sales)).toBe("measures");
    expect(segmentOf("sales.margin", sales)).toBe("unused");
    expect(segmentOf("sales.region", sales)).toBe("dimensions");
    expect(segmentOf("sales.store_id", sales)).toBe("keys");

    const returns = refs.get("returns")!;
    expect(segmentOf("returns.revenue", returns)).toBe("unused");
    expect(segmentOf("sales.revenue", returns)).toBe("unused");
    expect(segmentOf("returns.reason", returns)).toBe("levels");

    expect(refs.has("store")).toBe(false);
  });

  it("classifies every compound and calculated relationship operand by its declared table and attribute", () => {
    const physical = (id: string) => ({ kind: "physical" as const, id });
    const refs = segmentFactTables(tables, [
      {
        left_table_id: "sales", right_table_id: "store", left_column_id: null, right_column_id: null,
        key_pairs: [
          { left: physical("sales.customer_id"), right: physical("store.customer_id") },
          { left: physical("sales.country_id"), right: physical("store.country_id") },
        ],
      },
      {
        left_table_id: "store", right_table_id: "returns", left_column_id: null, right_column_id: null,
        key_pairs: [{ left: physical("store.id"), right: { kind: "user_defined", id: "returns.customer_uda" } }],
      },
    ], [], [], []);

    expect(segmentOf("sales.customer_id", refs.get("sales")!)).toBe("keys");
    expect(segmentOf("sales.country_id", refs.get("sales")!)).toBe("keys");
    const returns = refs.get("returns")!;
    expect(segmentOf("returns.customer_uda", returns)).toBe("keys");
    // The physical attribute has the same caption as the calculated operand.
    expect(segmentOf("returns.customer_id", returns)).toBe("unused");
  });
});
