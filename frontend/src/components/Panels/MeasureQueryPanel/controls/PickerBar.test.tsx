import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext, getMessages } from "../../../../i18n";
import { measuresApi } from "../../../../api/client";
import type { Dimension, Measure } from "../../../../api/types";
import PickerBar from "./PickerBar";
import DimChipList from "./DimChipList";

vi.mock("../../../../api/client", () => ({ measuresApi: { update: vi.fn().mockResolvedValue({}) } }));

const measure = { id: "m-a", name: "Revenue", display_name: "Revenue", default_agg: "sum" } as Measure;
const dimension = { id: "d-a", name: "Region", display_name: "Region" } as Dimension;
const excluded = "Unavailable in the current working scope";
const selectionsChange = vi.fn();
const rowsChange = vi.fn();
const colsChange = vi.fn();
const defaults = {
  maxRowDims: 2, maxColumnDims: 4,
  formats: new Map(), onFormatChange: vi.fn(), measures: [measure], dimensions: [dimension],
  selections: [{ measureId: measure.id, agg: "SUM" }], rowDimIds: [], colDimIds: [],
  executing: false, forceLive: false, runDisabled: false,
  onSelectionsChange: selectionsChange, onRowDimsChange: rowsChange, onColDimsChange: colsChange,
  onForceLiveChange: vi.fn(), onRun: vi.fn(),
};

function wrapper({ children }: { children: React.ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <I18nContext.Provider value={getMessages("en")}>{children}</I18nContext.Provider>
  </QueryClientProvider>;
}

beforeEach(() => vi.clearAllMocks());

describe("picker consumes current owner reasons", () => {
  it("does not add or change an excluded measure, but permits removing a stale local choice", () => {
    const view = render(<PickerBar {...defaults} disabledMeasureReasons={{ "m-a": excluded }} />, { wrapper });
    expect(screen.getByRole("combobox")).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("button", { name: "Edit measure format" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Add measure" }));
    const entry = screen.getByRole("menuitem", { name: /Revenue/ });
    expect(entry).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(entry);
    expect(selectionsChange).not.toHaveBeenCalled();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    view.rerender(<PickerBar {...defaults} disabledMeasureReasons={{ "m-a": excluded }} />);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(selectionsChange).toHaveBeenCalledWith([]);
  });

  it("rechecks an open dimension menu after its owner verdict changes and restores ordinary choices", () => {
    const change = vi.fn();
    const view = render(<DimChipList label="Rows" available={[dimension]} selectedIds={[]} max={3} onChange={change} />, { wrapper });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    view.rerender(<DimChipList label="Rows" available={[dimension]} selectedIds={[]} max={3}
      disabledReasons={{ "d-a": excluded }} onChange={change} />);
    fireEvent.click(screen.getByRole("menuitem", { name: "Region" }));
    expect(change).not.toHaveBeenCalled();
    view.rerender(<DimChipList label="Rows" available={[dimension]} selectedIds={[]} max={3} onChange={change} />);
    fireEvent.click(screen.getByRole("menuitem", { name: "Region" }));
    expect(change).toHaveBeenCalledWith(["d-a"]);
  });

  it("lets users remove saved fields that are absent from their deployed catalogue", () => {
    render(<PickerBar {...defaults} measures={[]} dimensions={[]} rowDimIds={[dimension.id]} />, { wrapper });
    expect(screen.getAllByText(/Unavailable field/)).toHaveLength(2);
    expect(screen.queryByText("Revenue")).toBeNull();
    expect(screen.queryByText("Region")).toBeNull();
    screen.getAllByRole("button", { name: "Remove" }).forEach(button => fireEvent.click(button));
    expect(selectionsChange).toHaveBeenCalledWith([]);
    expect(rowsChange).toHaveBeenCalledWith([]);
  });

  it("closes a format editor on scope change and never calls update for an excluded target", async () => {
    const margin: Measure = {
      ...measure, id: "margin", name: "Margin", display_name: "Margin",
      measure_type: "calculated", calc_agg_mode: "expression_as_written",
    };
    const formatChange = vi.fn();
    const props = { ...defaults, onFormatChange: formatChange, measures: [margin], selections: [{ measureId: margin.id, agg: "MAX" }] };
    const view = render(<PickerBar {...props} contextKey="group-a" />, { wrapper });
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.getByText("As defined")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Edit measure format" }));
    expect(screen.getByRole("menuitem", { name: /^Currency/ })).toBeInTheDocument();
    view.rerender(<PickerBar {...props} contextKey="group-b" />);
    await waitFor(() => expect(screen.queryByRole("menuitem", { name: /^Currency/ })).not.toBeInTheDocument());
    view.rerender(<PickerBar {...props} contextKey="group-b" disabledMeasureReasons={{ margin: excluded }} />);
    expect(screen.getByRole("button", { name: "Edit measure format" })).toBeDisabled();
    expect(formatChange).not.toHaveBeenCalled();
    view.rerender(<PickerBar {...props} contextKey="group-b" />);
    fireEvent.click(screen.getByRole("button", { name: "Edit measure format" }));
    fireEvent.click(within(screen.getByRole("menu")).getByRole("menuitem", { name: /^Percent \(12%\)/ }));
    expect(formatChange).toHaveBeenCalledExactlyOnceWith(props.selections[0], "percent");
    expect(measuresApi.update).not.toHaveBeenCalled();
    expect(screen.getByText("As defined")).toBeVisible();
    expect(selectionsChange).not.toHaveBeenCalled();
  });
});

it("adds a measure as defined and lets the user switch back from an explicit aggregation", () => {
  const view = render(<PickerBar {...defaults} selections={[]} />, { wrapper });
  fireEvent.click(screen.getByRole("button", { name: "Add measure" }));
  fireEvent.click(screen.getByRole("menuitem", { name: /Revenue/ }));
  expect(selectionsChange).toHaveBeenLastCalledWith([{ measureId: measure.id, agg: "" }]);

  selectionsChange.mockClear();
  view.rerender(<PickerBar {...defaults} />);
  fireEvent.mouseDown(screen.getByRole("combobox"));
  fireEvent.click(screen.getByRole("option", { name: "As defined" }));
  expect(selectionsChange).toHaveBeenLastCalledWith([{ measureId: measure.id, agg: "" }], 0);
});
