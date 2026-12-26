import { describe, expect, it } from "vitest";
import type { ModelTable } from "../../api/types";
import { getJoinConstraints } from "./JoinsPanel";

const t = (key: string) => key;
const table = (table_type: string) => ({ id: table_type, table_type }) as unknown as ModelTable;

describe("join types offered for a pair of tables", () => {
  it("keeps every join type between a fact and a calendar table and says which side keeps all rows", () => {
    const factToCalendar = getJoinConstraints(table("fact"), table("calendar"), t);
    expect([...factToCalendar.allowed].sort()).toEqual(["full", "inner", "left", "right"]);
    expect(factToCalendar.hint).toBe("joins.hintFactToCalendar");

    const calendarToFact = getJoinConstraints(table("calendar"), table("fact"), t);
    expect([...calendarToFact.allowed].sort()).toEqual(["full", "inner", "left", "right"]);
    expect(calendarToFact.hint).toBe("joins.hintCalendarToFact");
  });

  it("allows outer joins only on the fact side of a fact and dimension pair", () => {
    expect([...getJoinConstraints(table("fact"), table("dim_detail"), t).allowed].sort()).toEqual(["inner", "left"]);
    expect([...getJoinConstraints(table("dim_aggregate"), table("fact"), t).allowed].sort()).toEqual(["inner", "right"]);
  });

  it("gives no guidance for an unclassified table", () => {
    const result = getJoinConstraints(table("fact"), table("unclassified"), t);
    expect(result.allowed.size).toBe(4);
    expect(result.hint).toBeNull();
  });
});
