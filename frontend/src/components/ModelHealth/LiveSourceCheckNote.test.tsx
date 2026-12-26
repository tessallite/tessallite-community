import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { I18nContext, getMessages } from "../../i18n";
import type { ModelRevalidationReport } from "../../api/types";
import LiveSourceCheckNote from "./LiveSourceCheckNote";

const en = getMessages("en");

function noteText(checked: number, notChecked: number, complete: boolean): string {
  const report = {
    live_source_checked: complete,
    source_tables_checked: checked,
    source_tables_not_checked: notChecked,
  } as ModelRevalidationReport;
  const { container } = render(
    <I18nContext.Provider value={en}>
      <LiveSourceCheckNote report={report} />
    </I18nContext.Provider>,
  );
  return container.textContent ?? "";
}

describe("LiveSourceCheckNote", () => {
  it("names how many tables the live source answered for when some could not be checked", () => {
    const text = noteText(1, 19, false);
    expect(text).toContain("answered for 1 of 20 tables");
    expect(text).toContain("19 could not be checked");
  });

  it("says the live source was not inspected when no table answered", () => {
    expect(noteText(0, 3, false)).toBe("The live source was not inspected by this re-check.");
  });

  it("shows nothing when every table was checked", () => {
    expect(noteText(20, 0, true)).toBe("");
  });
});
