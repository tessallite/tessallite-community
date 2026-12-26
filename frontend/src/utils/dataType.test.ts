/**
 * "Is this a date or timestamp type" in TypeScript, run against the one truth
 * table the Python rule runs (`shared/schemas/date_type_cases.json`). A change
 * to either language that disagrees with the table fails here or in
 * `tessallite/tests/unit/test_date_type_classifier.py`.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  DATE_TYPE_TOKENS,
  TIMESTAMP_TYPE_TOKENS,
  isDateAnchorType,
} from "@tessallite/shared-ui/utils/dataType";

const table = JSON.parse(
  readFileSync(
    resolve(__dirname, "../../../shared/schemas/date_type_cases.json"),
    "utf8",
  ),
) as {
  date_types: string[];
  timestamp_types: string[];
  is_date_anchor_type: { data_type: string | null; expect: boolean }[];
};

describe("date and timestamp type classifier", () => {
  it("holds the tokens the truth table lists", () => {
    expect([...DATE_TYPE_TOKENS].sort()).toEqual([...table.date_types].sort());
    expect([...TIMESTAMP_TYPE_TOKENS].sort()).toEqual([...table.timestamp_types].sort());
  });

  it.each(table.is_date_anchor_type)("classifies $data_type", ({ data_type, expect: expected }) => {
    expect(isDateAnchorType(data_type)).toBe(expected);
  });
});
