import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { I18nContext } from "../../../../i18n";
import en from "../../../../i18n";
import { buildSlicerFilters } from "../drillRequest";
import type { Dimension, Measure } from "../../../../api/types";
import type { CellCoord } from "../types";
import type { DrillThroughResponse } from "../../../../api/types_domains/drill_refresh";

const drillThroughMock = vi.fn();

vi.mock("../../../../api/client", () => ({
  queryRouterApiClient: {
    drillThrough: (...args: unknown[]) => drillThroughMock(...args),
  },
}));

vi.mock("../export/download", async importOriginal => ({
  ...await importOriginal<typeof import("../export/download")>(), downloadText: vi.fn(),
}));

import DrillMiniPanel from "./DrillMiniPanel";
import { downloadText } from "../export/download";

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

const measure = {
  id: "m1",
  name: "revenue",
  display_name: "Revenue",
  measure_type: "standard",
} as Measure;

const coord: CellCoord = {
  rowKey: ["North"],
  colKey: [],
  rowValues: ["North"],
  colValues: [],
  measureValue: 10,
};

function response(routeType: string): DrillThroughResponse {
  return {
    columns: ["region", "revenue"],
    rows: [{ region: "North", revenue: 10 }],
    page: { cursor: "", next_cursor: null, has_more: false },
    drill_mode: "leaf",
    drill_dimension: null,
    hierarchy_path: [],
    drillable_hierarchies: [],
    route_type: routeType,
    execution_ms: 5,
    bytes_processed: 0,
    rows_returned: 1,
  };
}

// Bug-7281: DrillMiniPanel interpolated the raw backend `route_type` English
// string directly ("aggregate"/"pocket"/"source") instead of routing it
// through the shared translated label helper the pivot badge already uses
// (Bug-6282 precedent) — the drill panel and the pivot badge disagreed.
describe("DrillMiniPanel route-type label (Bug-7281)", () => {
  beforeEach(() => {
    drillThroughMock.mockReset();
  });

  it.each([
    ["aggregate", "Aggregate"],
    ["pocket", "Pocket"],
    ["source", "Source"],
    ["named_query", "Named query"],
  ])("translates route_type %s instead of printing it raw", async (routeType, expectedLabel) => {
    drillThroughMock.mockResolvedValue(response(routeType));
    render(
      <I18nContext.Provider value={en}>
        <DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} />
      </I18nContext.Provider>,
    );
    expect(await screen.findByText(new RegExp(`${escapeRegExp(expectedLabel)} ·`))).toBeTruthy();
    expect(screen.queryByText(new RegExp(`^${escapeRegExp(routeType)} ·`))).toBeNull();
  });
});
describe("current drill context", () => {
  beforeEach(() => drillThroughMock.mockReset());
  const scope = { personaId: "analyst", factGroupId: "sales", modelPersonas: {budget: "planner"}, modelFactGroups: {budget: "plan"}, principalKey: "reader", deployedVersionId: "v1" };
  it("abandons the export when the original deployment is no longer current", async () => {
    vi.mocked(downloadText).mockClear();
    drillThroughMock.mockResolvedValueOnce({...response("source"), cache_status: "cache_hit",
      freshness: {is_live: true, is_stale: false, last_refreshed_at: null}})
      .mockRejectedValueOnce({response: {status: 409, data: {detail: "Deployed model changed; reload its field surface"}}});
    render(<I18nContext.Provider value={en}><DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} scope={scope} /></I18nContext.Provider>);
    await screen.findByText("Cached result");
    expect(screen.queryByText("Current live data")).toBeNull();
    fireEvent.click(screen.getByRole("button", {name: /export all/i}));
    await screen.findByText(/model changed/i);
    expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({expected_deployed_version_id: "v1"}), undefined);
    expect(downloadText).not.toHaveBeenCalled();
    expect(screen.queryByText("North")).toBeNull();
  });
  it("drills a calculated operand from a scientific numeric member in plain decimals", async () => {
    drillThroughMock.mockResolvedValue(response("source"));
    const rate = { id: "rate", name: "rate", data_type: "NUMERIC" } as Dimension;
    render(<I18nContext.Provider value={en}><DrillMiniPanel measure={measure} coord={{...coord, rowValues: ["1E-7"]}} rowDims={[rate]} colDims={[]} /></I18nContext.Provider>);
    await screen.findByText("North");
    expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({
      grouping_levels: [{ column: "rate", op: "eq", value: "0.0000001" }],
    }), undefined);
  });
  it("forwards home and operand choices on every page", async () => {
    const filters = buildSlicerFilters([{ dimensionId: "account", op: "eq", values: ["9007199254740993.0"] }],
      new Map([["account", { name: "account", data_type: "BIGINT" } as Dimension]]));
    drillThroughMock.mockResolvedValue({...response("source"), page: {cursor: "page-one", next_cursor: "page-two", has_more: true}});
    render(<I18nContext.Provider value={en}><DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} personaId="analyst" filters={filters ?? undefined} scope={scope} /></I18nContext.Provider>);
    await screen.findByText("North");
    expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({fact_group_id: "sales", model_personas: {budget: "planner"}, model_fact_groups: {budget: "plan"}}), "analyst");
    fireEvent.click(screen.getByRole("button", {name: /next/i}));
    await waitFor(() => expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({expected_deployed_version_id: "v1", cursor: "page-two", fact_group_id: "sales", model_fact_groups: {budget: "plan"}}), "analyst"));
    for (const [, request] of drillThroughMock.mock.calls) {
      expect(request.filters).toEqual([{ column: "account", op: "eq", value: "9007199254740993" }]);
    }
  });
  it("does not fetch unresolved context and ignores an old response after a scope change", async () => {
    let finish!: (value: DrillThroughResponse) => void;
    drillThroughMock.mockImplementationOnce(() => new Promise((resolve) => {finish = resolve;}));
    const ui = (group: string, ready = true) => <I18nContext.Provider value={en}><DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} personaId="analyst" scope={{...scope, factGroupId: group}} scopeReady={ready} /></I18nContext.Provider>;
    const view = render(ui("sales", false));
    expect(drillThroughMock).not.toHaveBeenCalled();
    view.rerender(ui("sales"));
    await waitFor(() => expect(drillThroughMock).toHaveBeenCalled());
    view.rerender(ui("deleted", false));
    await act(async () => finish(response("source")));
    expect(screen.queryByText("North")).toBeNull();
    expect(drillThroughMock).not.toHaveBeenCalledWith("m1", expect.objectContaining({fact_group_id: "deleted"}), expect.anything());
  });
});
describe("excluded mini-drill action", () => {
  beforeEach(() => drillThroughMock.mockReset());
  it("does not call the actual drill API for a current excluded target", async () => {
    const blocked = "Unavailable in this group";
    const view = render(<DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]}
      scopeReady disabledReason={blocked} />);
    expect(drillThroughMock).not.toHaveBeenCalled();
    expect(screen.getByText(blocked)).toBeInTheDocument();
    drillThroughMock.mockResolvedValue(response("source"));
    view.rerender(<DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} scopeReady />);
    await waitFor(() => expect(drillThroughMock).toHaveBeenCalledWith(measure.id, expect.anything(), undefined));
  });
});

it("pages a larger governed result locally when the first page has no keyset", async () => {
  const rows = Array.from({length: 202}, (_, i) => ({region: "Member " + i, revenue: i}));
  drillThroughMock.mockReset()
    .mockResolvedValueOnce({...response("source"), rows: rows.slice(0, 50),
      page: {cursor: "start", next_cursor: null, has_more: true}})
    .mockResolvedValueOnce({...response("source"), reason: "Selected live source", rows});
  render(<I18nContext.Provider value={en}>
    <DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} personaId="analyst" />
  </I18nContext.Provider>);
  await screen.findByText("Member 0");
  fireEvent.click(screen.getByRole("button", {name: /next/i}));
  await screen.findByText("Member 50");
  expect(screen.getByText("Selected live source")).toBeTruthy();
  expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({limit: 10000, detail_rows: true}), "analyst");
  for (let i = 0; i < 3; i++) fireEvent.click(screen.getByRole("button", {name: /next/i}));
  expect(screen.getByText("Member 201")).toBeTruthy();
  expect(screen.getByRole("button", {name: /next/i})).toBeDisabled();
  fireEvent.click(screen.getByRole("button", {name: /prev/i}));
  expect(screen.getByText("Member 150")).toBeTruthy();
  expect(drillThroughMock).toHaveBeenCalledTimes(2);
});

it.each([
  ["a later page", /next/i, 1],
  ["the export of every row", /export all/i, 2],
])("shows the access denial and publishes no rows when %s is denied", async (_case, button, allowedReads) => {
  const first = {...response("source"), page: {cursor: "start", next_cursor: "p2", has_more: true}};
  const denied = {...response("source"), rows: [], security_rules_applied: ["__deny_all__"]};
  drillThroughMock.mockReset();
  for (let i = 0; i < allowedReads; i++) drillThroughMock.mockResolvedValueOnce(first);
  drillThroughMock.mockResolvedValueOnce(denied);
  vi.mocked(downloadText).mockClear();
  render(<I18nContext.Provider value={en}>
    <DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} personaId="analyst" />
  </I18nContext.Provider>);
  await screen.findByText("North");
  fireEvent.click(screen.getByRole("button", {name: button}));
  await screen.findByText(/do not grant you access to any rows/);
  expect(screen.queryByText("North")).toBeNull();
  expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({cursor: "p2"}), "analyst");
  expect(downloadText).not.toHaveBeenCalled();
});

it.each([125, 75])("recovers a lost second cursor with a governed window of %i rows", async count => {
  const rows = Array.from({length: 125}, (_, i) => ({region: "Row " + (i + 1), revenue: i}));
  drillThroughMock.mockReset()
    .mockResolvedValueOnce({...response("source"), rows: rows.slice(0, 50),
      page: {cursor: "start", next_cursor: "second", has_more: true}})
    .mockResolvedValueOnce({...response("source"), rows: rows.slice(50, 100),
      page: {cursor: "second", next_cursor: null, has_more: true}})
    .mockResolvedValueOnce({...response("source"), rows: rows.slice(0, count),
      page: {cursor: "start", next_cursor: null, has_more: count < rows.length}});
  render(<I18nContext.Provider value={en}>
    <DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} />
  </I18nContext.Provider>);
  await screen.findByText("Row 1");
  const next = () => screen.getByRole("button", {name: /next/i});
  const previous = () => screen.getByRole("button", {name: /prev/i});
  fireEvent.click(next());
  await screen.findByText("Row 51");
  expect(screen.getByText("Row 100")).toBeTruthy();
  fireEvent.click(next());
  if (count < 101) {
    await screen.findByText(/Only part of the result/);
    expect(next()).toBeDisabled();
    expect(screen.getByText("Row 100")).toBeTruthy();
  } else {
    await screen.findByText("Row 101");
    expect(screen.getByText("Row 125")).toBeTruthy();
    expect(screen.queryByText("Row 100")).toBeNull();
    expect(next()).toBeDisabled();
    fireEvent.click(previous());
    expect(screen.getByText("Row 51")).toBeTruthy();
    fireEvent.click(previous());
    expect(screen.getByText("Row 1")).toBeTruthy();
  }
  expect(drillThroughMock).toHaveBeenCalledTimes(3);
});

it.each([/next/i, /export all/i])("rejects a new default persona on %s", async button => {
  const west = {...response("source"), persona_id: "west", page: {cursor: "", next_cursor: null, has_more: true}};
  drillThroughMock.mockReset().mockResolvedValueOnce(west)
    .mockResolvedValueOnce({...west, persona_id: "east", rows: [{region: "East"}]});
  vi.mocked(downloadText).mockClear();
  render(<I18nContext.Provider value={en}>
    <DrillMiniPanel measure={measure} coord={coord} rowDims={[]} colDims={[]} />
  </I18nContext.Provider>);
  await screen.findByText("North");
  fireEvent.click(screen.getByRole("button", {name: button}));
  await screen.findByText(/drill access changed/i);
  expect(drillThroughMock).toHaveBeenLastCalledWith("m1", expect.objectContaining({limit: 10000}), "west");
  expect(screen.queryByText("North")).toBeNull();
  expect(screen.queryByText("East")).toBeNull();
  expect(downloadText).not.toHaveBeenCalled();
});
