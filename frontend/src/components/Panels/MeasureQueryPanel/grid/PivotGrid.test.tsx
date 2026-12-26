import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { PivotSort } from "../../../../api/client";
import type { Dimension, ExecuteResponse, Measure } from "../../../../api/types";
import { I18nContext } from "../../../../i18n";
import en from "../../../../i18n";
import { buildColumnMeasures } from "../measureColumns";
import { computePivot, memberKey } from "../pivot";
import { computeTotals } from "../totals";
import type { CellCoord } from "../types";
import PivotGrid, { type ConditionalFormat } from "./PivotGrid";
import { pivotSortMeasureIdentity, resolvePivotSort, restorePivotSort, sortedPivotRows } from "./sortState";
import { buildPivotViewConfig, parsePivotViewSortConfig } from "../../../../api/client";

const measure = {
  id: "measure-revenue",
  name: "revenue",
  display_name: "Revenue",
  measure_type: "standard",
  default_agg: "SUM",
  is_additive: true,
  format: null,
} as Measure;

it("restores a saved sort for the model-defined balance beside an explicit sum", () => {
  const columns = buildColumnMeasures(
    [{ measureId: measure.id, agg: "SUM" }, { measureId: measure.id, agg: "" }],
    [{ ...measure, semi_additive_behavior: "last_non_empty" }],
    key => key,
  );
  const sort: PivotSort = {
    measure: pivotSortMeasureIdentity(columns, 1),
    target: { kind: "grand" },
    direction: "desc",
  };
  const saved = JSON.parse(JSON.stringify(buildPivotViewConfig({}, sort)));
  expect(resolvePivotSort(parsePivotViewSortConfig(saved).sort, columns, []))
    .toMatchObject({ measureName: columns[1].name, measureIndex: 1, dir: "desc" });
});

it("sorts exact NUMERIC text by value", () => {
  const model = computePivot({ rows: [
    { region: "North", city: "A", revenue: "9007199254740993" },
    { region: "North", city: "B", revenue: "9007199254740992" },
  ] } as ExecuteResponse, measure, [dimension("region"), dimension("city")], []);
  const sort: PivotSort = {
    measure: { measureId: measure.id, aggregation: "SUM", occurrence: 0 },
    target: { kind: "grand" },
    direction: "asc",
  };
  expect(sortedPivotRows(model, [measure], sort, new Map([[measure.name, computeTotals(model, measure)]]))).toEqual([["North", "B"], ["North", "A"]]);
});

it.each([2026, new Date('2026-01-01T00:00:00.000Z')])(
  'Bug-12439 restores a historical version-2 numeric or date sort (%s)', (value) => {
    const saved = JSON.parse(JSON.stringify({ configVersion: 2, sort: {
      measure: { measureId: measure.id, aggregation: 'SUM', occurrence: 0 },
      target: { kind: 'column', columnKey: [value instanceof Date ? value.toISOString() : String(value)] },
      direction: 'desc',
    } }));
    const model = computePivot({ rows: [
      { region: 'North', city: 'Boston', year: value, revenue: 10 },
      { region: 'North', city: 'New York', year: value, revenue: 20 },
    ] } as ExecuteResponse, measure, [dimension('region'), dimension('city')], [dimension('year')]);
    const parsed = parsePivotViewSortConfig(saved);
    expect(parsed.issue).toBeNull();
    expect(resolvePivotSort(parsed.sort, [measure], model.colKeys)).toMatchObject({ ckIndex: 0, dir: 'desc' });
    expect(sortedPivotRows(model, [measure], parsed.sort)).toEqual([['North', 'New York'], ['North', 'Boston']]);
  },
);

function dimension(id: string): Dimension {
  return { id, name: id, display_name: id } as Dimension;
}

const response = {
  rows: [
    { region: "North", city: "Boston", year: 2024, month: "Jan", revenue: 10 },
    { region: "North", city: "New York", year: 2024, month: "Feb", revenue: 20 },
    { region: "South", city: "Austin", year: 2025, month: "Jan", revenue: 30 },
    { region: "South", city: "Dallas", year: 2025, month: "Feb", revenue: 40 },
  ],
} as ExecuteResponse;

function renderTotals(onCellClick: (coord: CellCoord, clicked: Measure) => void) {
  const model = computePivot(
    response,
    measure,
    [dimension("region"), dimension("city")],
    [dimension("year"), dimension("month")],
  );
  return render(
    <I18nContext.Provider value={en}>
      <PivotGrid
        model={model}
        measure={measure}
        allTotals={new Map([[measure.name, computeTotals(model, measure)]])}
        showSubtotals
        showGrandTotals
        emptyCellMode="blank"
        conditionalFormat={{ kind: "none" }}
        sort={null}
        onSortChange={vi.fn()}
        onCellClick={onCellClick}
      />
    </I18nContext.Provider>,
  );
}

describe("PivotGrid total-cell drill coordinates (Bug-8047)", () => {
  const expected: Array<[string, unknown[], unknown[]]> = [
    ["row-subtotal", ["North"], [2024, "Feb"]],
    ["column-subtotal", ["North", "Boston"], [2024]],
    ["cross-subtotal", ["North"], [2024]],
    ["row-grand", ["North", "Boston"], []],
    ["column-grand", [], [2024, "Feb"]],
    ["grand-grand", [], []],
  ];

  it.each(expected)("makes the %s total drillable at its exact retained grain", (kind, rowValues, colValues) => {
    const onCellClick = vi.fn();
    const { container } = renderTotals(onCellClick);
    const cell = container.querySelector<HTMLElement>(`[data-total-kind="${kind}"]`);
    expect(cell).not.toBeNull();
    expect(cell).toHaveAttribute("tabindex", "0");
    fireEvent.click(cell!);
    expect(onCellClick).toHaveBeenCalledTimes(1);
    expect(onCellClick.mock.calls[0][0]).toMatchObject({ rowValues, colValues });
    expect(onCellClick.mock.calls[0][1]).toBe(measure);
  });

  it("supports keyboard activation for total cells", () => {
    const onCellClick = vi.fn();
    const { container } = renderTotals(onCellClick);
    const grandGrand = container.querySelector<HTMLElement>('[data-total-kind="grand-grand"]')!;
    fireEvent.keyDown(grandGrand, { key: "Enter" });
    expect(onCellClick).toHaveBeenCalledWith(
      expect.objectContaining({ rowValues: [], colValues: [] }),
      measure,
    );
  });
});

describe("PivotGrid drillable total-cell accessible names (Bug-8505)", () => {
  // The aria-label REPLACES the cell text for assistive technology, so it must
  // restate the value and identify which total this is; otherwise every total
  // cell announces the same string and the number is lost entirely.
  const expectedLabels: Array<[string, string]> = [
    ["row-subtotal", "20. Revenue. Row: Subtotal: North. Column: 2024 / Feb. Activate to drill through."],
    ["column-subtotal", "10. Revenue. Row: North / Boston. Column: Subtotal: 2024. Activate to drill through."],
    ["cross-subtotal", "30. Revenue. Row: Subtotal: North. Column: Subtotal: 2024. Activate to drill through."],
    ["row-grand", "10. Revenue. Row: North / Boston. Column: Total. Activate to drill through."],
    ["column-grand", "20. Revenue. Row: Total. Column: 2024 / Feb. Activate to drill through."],
    ["grand-grand", "100. Revenue. Row: Total. Column: Total. Activate to drill through."],
  ];

  it.each(expectedLabels)("names the %s cell with its value and grain", (kind, label) => {
    const { container } = renderTotals(vi.fn());
    const cell = container.querySelector<HTMLElement>(`[data-total-kind="${kind}"]`);
    expect(cell).not.toBeNull();
    expect(cell).toHaveAttribute("aria-label", label);
  });

  it("gives every drillable total cell a distinct accessible name", () => {
    const { container } = renderTotals(vi.fn());
    const labels = Array.from(container.querySelectorAll<HTMLElement>("[data-total-kind]"))
      .map((cell) => cell.getAttribute("aria-label"))
      .filter((label): label is string => label !== null);
    expect(labels.length).toBeGreaterThan(1);
    expect(new Set(labels).size).toBe(labels.length);
  });

  it("omits the column clause when the pivot has no column dimensions", () => {
    const flat = {
      rows: [{ region: "North", revenue: 10 }],
    } as ExecuteResponse;
    const model = computePivot(flat, measure, [dimension("region")], []);
    const { container } = render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          allTotals={new Map([[measure.name, computeTotals(model, measure)]])}
          showSubtotals={false}
          showGrandTotals
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={null}
          onSortChange={vi.fn()}
          onCellClick={vi.fn()}
        />
      </I18nContext.Provider>,
    );
    const grand = container.querySelector<HTMLElement>('[data-total-kind="grand-grand"]');
    expect(grand).not.toBeNull();
    expect(grand).toHaveAttribute(
      "aria-label",
      "10. Revenue. Row: Total. Activate to drill through.",
    );
  });
});

describe("PivotGrid drillable value cells are keyboard-accessible (Bug-8514)", () => {
  // Total cells already carried tabIndex/Enter-Space/aria-label (Bug-8505); the
  // ordinary data value cells were mouse-only (onClick only, no keyboard path
  // and no accessible name distinguishing one cell's grain from another's).
  it("gives a drillable value cell tabIndex 0 and a grain-specific accessible name", () => {
    const onCellClick = vi.fn();
    const { container } = renderTotals(onCellClick);
    const cell = screen.getByLabelText("10. Revenue. Row: North / Boston. Column: 2024 / Jan. Activate to drill through.");
    expect(container.contains(cell)).toBe(true);
    expect(cell).toHaveAttribute("tabindex", "0");
  });

  it("supports keyboard activation (Enter/Space) for a value cell", () => {
    const onCellClick = vi.fn();
    renderTotals(onCellClick);
    const cell = screen.getByLabelText("10. Revenue. Row: North / Boston. Column: 2024 / Jan. Activate to drill through.");
    fireEvent.keyDown(cell, { key: "Enter" });
    expect(onCellClick).toHaveBeenCalledTimes(1);
    expect(onCellClick.mock.calls[0][0]).toMatchObject({ rowValues: ["North", "Boston"], colValues: [2024, "Jan"] });
    fireEvent.keyDown(cell, { key: " " });
    expect(onCellClick).toHaveBeenCalledTimes(2);
  });

  it("does not make a non-clickable (record-count) measure's value cell focusable", () => {
    const recordCountMeasure = { ...measure, id: "record-count", name: "Record Count", _recordCount: true } as Measure & { _recordCount: boolean };
    const model = computePivot(response, recordCountMeasure, [dimension("region"), dimension("city")], [dimension("year"), dimension("month")]);
    const { container } = render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={recordCountMeasure}
          allTotals={new Map()}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={null}
          onSortChange={vi.fn()}
          onCellClick={vi.fn()}
        />
      </I18nContext.Provider>,
    );
    const dataCells = container.querySelectorAll("td");
    dataCells.forEach((cell) => {
      if (cell.textContent === "10") {
        expect(cell).not.toHaveAttribute("tabindex");
        expect(cell).not.toHaveAttribute("aria-label");
      }
    });
  });
});

describe("PivotGrid controlled saved sort (Bug-8069)", () => {
  it("restores both repeated legacy SUM sorts to their original columns", () => {
    const asDefined = { measureId: measure.id, agg: "" };
    const summed = { measureId: measure.id, agg: "SUM" };
    const historical = buildColumnMeasures([summed, asDefined], [measure], (key) => key, "v2");
    const columns = buildColumnMeasures([asDefined, summed], [measure], (key) => key);
    const reordered = buildColumnMeasures([summed, asDefined], [measure], (key) => key);

    for (const occurrence of [0, 1]) {
      const sort = restorePivotSort({
        measure: { measureId: measure.id, aggregation: "SUM", occurrence },
        target: { kind: "grand" },
        direction: "desc",
      }, columns, [], historical);
      expect(resolvePivotSort(sort, columns, [])).toMatchObject({ measureIndex: occurrence, dir: "desc" });
      expect(resolvePivotSort(sort, reordered, [])).toMatchObject({ measureIndex: 1 - occurrence });
    }
  });

  it.each([
    ["asc" as const, [["North", "Boston"], ["North", "New York"]]],
    ["desc" as const, [["North", "New York"], ["North", "Boston"]]],
  ])("applies a restored %s sort visibly and reports the rendered order", async (direction, expectedOrder) => {
    const flat = {
      rows: [
        { region: "North", city: "Boston", revenue: 10 },
        { region: "North", city: "New York", revenue: 20 },
      ],
    } as ExecuteResponse;
    const model = computePivot(flat, measure, [dimension("region"), dimension("city")], []);
    const sort: PivotSort = {
      measure: { measureId: measure.id, aggregation: "SUM", occurrence: 0 },
      target: { kind: "column", columnKey: [] },
      direction,
    };
    const onRowOrderChange = vi.fn();
    render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={sort}
          onSortChange={vi.fn()}
          onRowOrderChange={onRowOrderChange}
        />
      </I18nContext.Provider>,
    );
    expect(screen.getByRole("columnheader", { name: /Revenue/i })).toHaveAttribute(
      "aria-sort",
      direction === "asc" ? "ascending" : "descending",
    );
    await waitFor(() => {
      expect(onRowOrderChange).toHaveBeenLastCalledWith(expectedOrder);
    });
  });

  it("resolves the exact repeated-measure occurrence, column tuple, and grand target", () => {
    const columns = [
      { ...measure, name: "revenue__avg__0", _measureId: measure.id, _agg: "AVG" },
      { ...measure, name: "revenue__sum__1", _measureId: measure.id, _agg: "SUM" },
      { ...measure, name: "revenue__avg__2", _measureId: measure.id, _agg: "AVG" },
    ] as Measure[];
    expect(resolvePivotSort({
      measure: { measureId: measure.id, aggregation: "AVG", occurrence: 1 },
      target: { kind: "column", columnKey: ["2026", "Q1"] },
      direction: "desc",
    }, columns, [["2025", "Q4"], ["2026", "Q1"]])).toMatchObject({
      measureIndex: 2,
      ckIndex: 1,
      dir: "desc",
    });
    expect(resolvePivotSort({
      measure: { measureId: measure.id, aggregation: "SUM", occurrence: 0 },
      target: { kind: "grand" },
      direction: "asc",
    }, columns, [])).toMatchObject({ measureIndex: 1, ckIndex: "grand", dir: "asc" });
  });

  it("reports a stale saved sort whose measure or exact column tuple is missing", async () => {
    const flat = {
      rows: [{ region: "North", year: 2024, revenue: 10 }],
    } as ExecuteResponse;
    const model = computePivot(flat, measure, [dimension("region")], [dimension("year")]);
    const onSortInvalid = vi.fn();
    const { rerender } = render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={{
            measure: { measureId: measure.id, aggregation: "SUM", occurrence: 0 },
            target: { kind: "column", columnKey: ["2099"] },
            direction: "asc",
          }}
          onSortChange={vi.fn()}
          onSortInvalid={onSortInvalid}
        />
      </I18nContext.Provider>,
    );
    await waitFor(() => expect(onSortInvalid).toHaveBeenCalledTimes(1));

    onSortInvalid.mockClear();
    rerender(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={{
            measure: { measureId: "missing-measure", aggregation: "SUM", occurrence: 0 },
            target: { kind: "column", columnKey: ["2024"] },
            direction: "desc",
          }}
          onSortChange={vi.fn()}
          onSortInvalid={onSortInvalid}
        />
      </I18nContext.Provider>,
    );
    await waitFor(() => expect(onSortInvalid).toHaveBeenCalledTimes(1));
  });
});

describe("PivotGrid member captions (Bug-12113)", () => {
  it("shows NULL and empty text as italic placeholders and a literal \"(null)\" as written", () => {
    const model = computePivot(
      {
        rows: [
          { region: null, revenue: 5 },
          { region: "(null)", revenue: 7 },
          { region: "", revenue: 11 },
        ],
      } as ExecuteResponse,
      measure,
      [dimension("region")],
      [],
    );
    render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          allTotals={new Map()}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={{ kind: "none" }}
          sort={null}
          onSortChange={vi.fn()}
        />
      </I18nContext.Provider>,
    );
    const nullCaptions = screen.getAllByText("(null)");
    expect(nullCaptions).toHaveLength(2);
    const italic = nullCaptions.filter((el) => getComputedStyle(el).fontStyle === "italic");
    expect(italic).toHaveLength(1);
    expect(getComputedStyle(screen.getByText("(empty)")).fontStyle).toBe("italic");
    const rows = screen.getAllByRole("row").slice(1).map((row) => row.textContent);
    expect(rows).toEqual(["(empty)11", "(null)7", "(null)5"]);
  });
});


it.each([2026, new Date('2026-01-01T00:00:00.000Z')])(
  'Bug-12478 refuses ambiguous historical captions on saved-view reload (%s)', value => {
    const caption = value instanceof Date ? value.toISOString() : String(value);
    const keys = [[memberKey(value)], [memberKey(caption)]];
    const sort: PivotSort = {
      measure: { measureId: measure.id, aggregation: 'SUM', occurrence: 0 },
      target: { kind: 'column', columnKey: [caption] }, direction: 'desc',
    };
    const reload = (sort: PivotSort) => parsePivotViewSortConfig(JSON.parse(JSON.stringify({ configVersion: 2, sort }))).sort;
    expect(resolvePivotSort(reload(sort), [measure], keys)).toBeNull();
    expect(resolvePivotSort(reload(sort), [measure], [...keys].reverse())).toBeNull();
    for (const [index, key] of keys.entries()) {
      expect(resolvePivotSort(reload({ ...sort, target: { kind: 'column', columnKey: key, keyFormat: 'typed' } }),
        [measure], keys)).toMatchObject({ ckIndex: index });
    }
  },
);


it('Bug-12478 migrates each legacy tuple part even alongside an encoded NULL', () => {
  const sort: PivotSort = {
    measure: { measureId: measure.id, aggregation: 'SUM', occurrence: 0 },
    target: { kind: 'column', columnKey: [memberKey(null), '2026'] }, direction: 'desc',
  };
  expect(resolvePivotSort(sort, [measure], [
    [memberKey(null), memberKey(2026)], [memberKey(null), memberKey('2026')],
  ])).toBeNull();
});

it("shades exact decimal cells and says which totals the browser added up", async () => {
  const model = computePivot({ rows: [
    { region: "North", revenue: "120.50" },
    { region: "South", revenue: "99.99" },
  ] } as ExecuteResponse, measure, [dimension("region")], []);
  const average = { ...measure, name: "avg_price", is_additive: false } as Measure;
  const averageModel = computePivot({ rows: [
    { region: "North", avg_price: 2 },
    { region: "South", avg_price: 4 },
  ] } as ExecuteResponse, average, [dimension("region")], []);
  const renderGrid = (pivotMeasure: Measure, pivotModel: typeof model) => render(
    <I18nContext.Provider value={en}>
      <PivotGrid
        model={pivotModel}
        measure={pivotMeasure}
        allTotals={new Map([[pivotMeasure.name, computeTotals(pivotModel, pivotMeasure)]])}
        showSubtotals={false}
        showGrandTotals
        emptyCellMode="blank"
        conditionalFormat={{ kind: "threshold", threshold: 100, below: "#ff0000", above: "#00ff00" }}
        sort={null}
        onSortChange={vi.fn()}
      />
    </I18nContext.Provider>,
  );

  const { container, unmount } = renderGrid(measure, model);
  // The first match is the detail cell; the row's grand total repeats its value.
  expect(getComputedStyle(screen.getAllByText("120.50")[0].closest("td")!).backgroundColor).toBe("rgb(0, 255, 0)");
  expect(getComputedStyle(screen.getAllByText("99.99")[0].closest("td")!).backgroundColor).toBe("rgb(255, 0, 0)");
  const summed = container.querySelector('[data-total-kind="row-grand"]');
  expect(summed).toHaveAttribute("data-total-source", "browser");
  fireEvent.mouseOver(summed!);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Added up in your browser from the cells shown");
  unmount();

  // A total the browser cannot add up is not labelled as summed.
  const { container: other } = renderGrid(average, averageModel);
  expect(other.querySelector('[data-total-kind="row-grand"]')).not.toHaveAttribute("data-total-source");
});

it("keeps exact decimals apart on colour scales and data bars, including a range of one value", () => {
  const renderGrid = (values: string[], conditionalFormat: ConditionalFormat) => {
    const model = computePivot({
      rows: values.map((revenue, index) => ({ region: ["North", "South"][index], revenue })),
    } as ExecuteResponse, measure, [dimension("region")], []);
    return render(
      <I18nContext.Provider value={en}>
        <PivotGrid
          model={model}
          measure={measure}
          showSubtotals={false}
          showGrandTotals={false}
          emptyCellMode="blank"
          conditionalFormat={conditionalFormat}
          sort={null}
          onSortChange={vi.fn()}
        />
      </I18nContext.Provider>,
    );
  };
  const background = (text: string) => getComputedStyle(screen.getByText(text).closest("td")!).backgroundColor;
  const scale: ConditionalFormat = { kind: "color-scale", low: "#ff0000", high: "#00ff00" };

  const extreme = renderGrid(["-1.25", "0.00"], {
    kind: "threshold", threshold: "-1e1000000000", below: "#ff0000", above: "#00ff00",
  });
  expect(background("-1.25")).toBe("rgb(0, 255, 0)");
  expect(background("0.00")).toBe("rgb(0, 255, 0)");
  extreme.unmount();

  const distinct = renderGrid(["9007199254740992.00", "9007199254740992.25"], scale);
  expect(background("9007199254740992.00")).toBe("rgb(255, 0, 0)");
  expect(background("9007199254740992.25")).toBe("rgb(0, 255, 0)");
  distinct.unmount();

  const constant = renderGrid(["9007199254740992.00", "9007199254740992.0"], scale);
  expect(background("9007199254740992.00")).toBe("rgb(255, 0, 0)");
  expect(background("9007199254740992.0")).toBe("rgb(255, 0, 0)");
  constant.unmount();

  const bars = renderGrid(["9007199254740992.00", "9007199254740992.25"], { kind: "data-bars", color: "#0000ff" });
  const css = Array.from(document.querySelectorAll("style"), style => style.textContent).join("");
  expect(css).toContain("linear-gradient(to right, #0000ff40 0%, transparent 0%)");
  expect(css).toContain("linear-gradient(to right, #0000ff40 100%, transparent 100%)");
  expect(css).not.toContain("NaN");
  bars.unmount();
});
