import { describe, it, expect, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { I18nContext, loadLocale } from "../../i18n";
import en from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";
import StatusBar from "./StatusBar";
import { validationCounts } from "./validationCounts";

function renderBar(messages = en, tableCount = 17) {
  return render(
    <I18nContext.Provider value={messages}>
      <StatusBar tableCount={tableCount} joinCount={23} dimCount={124} measCount={46} aggCount={145}
        sourceCount={2} hierarchyCount={3} pocketCount={1} hasTarget selectedName="payments" />
    </I18nContext.Provider>,
  );
}

describe("StatusBar (redesign spec 9)", () => {
  beforeEach(() => {
    localStorage.removeItem("builder.statusbar.expanded");
    act(() => useBuilderStore.getState().reset());
  });

  it("is collapsed by default and still shows a new warning", () => {
    act(() => useBuilderStore.getState().setValidationIssues([{ id: "w", severity: "warning", message: "m" }]));
    renderBar();
    expect(screen.getByTestId("statusbar")).toHaveAttribute("data-expanded", "false");
    expect(screen.queryByTestId("statusbar-count-tables")).toBeNull();
    expect(screen.getByTestId("validation-summary")).toHaveTextContent("1 warning");
  });

  it.each([
    ["ar", 3, "3 جداول", "مصدران (2)"],
    ["fr", 0, "0 table", "2 sources"],
  ] as const)("uses independent object counts in %s", async (locale, count, tables, sources) => {
    renderBar(await loadLocale(locale), count);
    fireEvent.click(screen.getByTestId("statusbar-toggle"));
    expect(screen.getByTestId("statusbar-count-tables")).toHaveTextContent(tables);
    expect(screen.getByTestId("statusbar-count-sources")).toHaveTextContent(sources);
  });

  it("keeps every count from the old bar when expanded and opens the matching panel", () => {
    renderBar();
    fireEvent.click(screen.getByTestId("statusbar-toggle"));
    const expected: Record<string, string> = {
      tables: "sources", joins: "joins", dimensions: "dimensions", measures: "measures",
      aggregates: "aggregates", sources: "sources", hierarchies: "hierarchies", pockets: "pockets",
    };
    for (const [key, panel] of Object.entries(expected)) {
      fireEvent.click(screen.getByTestId(`statusbar-count-${key}`));
      expect(useBuilderStore.getState().activePanel).toBe(panel);
    }
    expect(screen.getByText("Target set")).toBeInTheDocument();
    expect(screen.getByText("Selected: payments")).toBeInTheDocument();
    expect(localStorage.getItem("builder.statusbar.expanded")).toBe("true");
  });

  it("status-count navigation exits join-drawing mode before switching panels", () => {
    act(() => useBuilderStore.getState().setConnectingMode(true));
    renderBar();
    fireEvent.click(screen.getByTestId("statusbar-toggle"));
    fireEvent.click(screen.getByTestId("statusbar-count-dimensions"));
    expect(useBuilderStore.getState().activePanel).toBe("dimensions");
    expect(useBuilderStore.getState().isConnectingMode).toBe(false);
  });

  it("counts issues with the same function the header uses", () => {
    const issues = [
      { id: "1", severity: "error" as const, message: "a" },
      { id: "2", severity: "warning" as const, message: "b" },
      { id: "3", severity: "warning" as const, message: "c" },
      { id: "4", severity: "info" as const, message: "d" },
    ];
    expect(validationCounts(issues)).toEqual({ errors: 1, warnings: 2, infos: 1, total: 4 });
    act(() => useBuilderStore.getState().setValidationIssues(issues));
    renderBar();
    expect(screen.getByTestId("validation-summary")).toHaveTextContent("1 error · 2 warnings · 1 notice");
  });
});
