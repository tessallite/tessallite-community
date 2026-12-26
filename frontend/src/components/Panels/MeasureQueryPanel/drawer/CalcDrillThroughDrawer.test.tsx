import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { I18nContext } from "../../../../i18n";
import en from "../../../../i18n";
import type { Dimension, Measure } from "../../../../api/types";
import { buildSlicerFilters } from "../drillRequest";
import type { DrillContext } from "../types";
import CalcDrillThroughDrawer from "./CalcDrillThroughDrawer";
import { queryRouterApiClient } from "../../../../api/client";
vi.mock("../../../../api/client", () => ({queryRouterApiClient: {drillThrough: vi.fn().mockResolvedValue({
  columns: [], rows: [], page: {cursor: "", has_more: false}, route_type: "source", execution_ms: 0,
})}}));

function dim(name: string, displayName: string): Dimension {
  return { id: name, name, display_name: displayName } as Dimension;
}

const calcMeasure = {
  id: "calc-1",
  name: "margin_pct",
  display_name: "Margin %",
  measure_type: "calculated",
  expression: null,
  format: null,
} as Measure;

const region = dim("region", "Region");
const city = dim("city", "City");

const context: DrillContext = {
  measure: calcMeasure,
  coord: {
    rowKey: ["north"],
    colKey: ["2024"],
    rowValues: ["north"],
    colValues: ["2024"],
    measureValue: 0.42,
  },
};

// Bug-7282: the coordinate chips interpolated the technical dimension name
// (`d.name`) directly — the sibling DrillThroughPanel already fixed the exact
// same class of bug (Bug-6285) by preferring `display_name`, but this drawer
// was missed.
describe("CalcDrillThroughDrawer coordinate chips show display names (Bug-7282)", () => {
  it("uses display_name for the row/column coordinate chips, not the technical name", () => {
    render(
      <I18nContext.Provider value={en}>
        <CalcDrillThroughDrawer
          open
          context={context}
          rowDims={[region]}
          colDims={[city]}
          allMeasures={[calcMeasure]}
          onClose={vi.fn()}
        />
      </I18nContext.Provider>,
    );
    expect(screen.getByText("Region = north")).toBeTruthy();
    expect(screen.getByText("City = 2024")).toBeTruthy();
    expect(screen.queryByText("region = north")).toBeNull();
    expect(screen.queryByText("city = 2024")).toBeNull();
  });
});

describe("CalcDrillThroughDrawer expand / retract", () => {
  it("toggles between the default width and full window width", async () => {
    render(
      <I18nContext.Provider value={en}>
        <CalcDrillThroughDrawer
          open
          context={context}
          rowDims={[region]}
          colDims={[city]}
          allMeasures={[calcMeasure]}
          onClose={vi.fn()}
        />
      </I18nContext.Provider>,
    );
    const paper = document.querySelector(".MuiDrawer-paper") as HTMLElement;
    expect(getComputedStyle(paper).width).not.toBe("100vw");

    await userEvent.click(screen.getByRole("button", { name: en["drawer.expandPanel"] }));
    expect(getComputedStyle(paper).width).toBe("100vw");

    await userEvent.click(screen.getByRole("button", { name: en["drawer.retractPanel"] }));
    expect(getComputedStyle(paper).width).not.toBe("100vw");
  });
});
describe("calculated drill scope forwarding", () => {
  it("sends the existing drawer scope into the actual child drill request", async () => {
    const revenue = {id: "revenue", name: "revenue", measure_type: "standard"} as Measure;
    const filters = buildSlicerFilters([
      { dimensionId: "rate", op: "between", values: ["0.0000001", "0.00001"] },
      { dimensionId: "units", op: "gt", values: ["0.00001"] },
    ], new Map([
      ["rate", { ...dim("rate", "Rate"), data_type: "numeric(12,7)" }],
      ["units", { ...dim("units", "Units"), data_type: "INTEGER" }],
    ]));
    render(<I18nContext.Provider value={en}><CalcDrillThroughDrawer open context={{...context, measure: {...calcMeasure, referenced_measure_names: ["revenue"]}}}
      filters={filters ?? undefined} rowDims={[region]} colDims={[]} allMeasures={[revenue]} personaId="analyst" scope={{factGroupId: "sales", modelFactGroups: {budget: "plan"}}} scopeReady onClose={vi.fn()} /></I18nContext.Provider>);
    await waitFor(() => expect(queryRouterApiClient.drillThrough).toHaveBeenCalledWith("revenue", expect.objectContaining({
      fact_group_id: "sales", model_fact_groups: {budget: "plan"},
      filters: [
        { column: "rate", op: "between", value: ["0.0000001", "0.00001"] },
        { column: "units", op: "gte", value: 1 },
      ],
    }), "analyst"));
  });
});
