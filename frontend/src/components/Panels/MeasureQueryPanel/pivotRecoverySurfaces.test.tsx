import * as defaults from "../../../api/systemDefaults";
import browserDefaults from "../../../api/browserDefaults.fixture.json";
/**
 * Bug-8182 (review B4): every pivot recovery surface — the parent panel PLUS the
 * slicer member lookup, the primary drill-through, and the calculated-measure
 * drill — leads with a friendly message and keeps raw backend/transport text
 * behind the collapsed (unmounted) accordion. These tests render each surface
 * with a failing query and assert the friendly-primary / raw-collapsed contract.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { useBuilderStore } from "../../../store/builderStore";
import MeasureQueryPanel from "./index";
import { useState, type ReactNode } from "react";
import { act, configure, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach, onTestFinished, type Mock } from "vitest";
import { I18nContext, loadLocale } from "../../../i18n";
import en from "../../../i18n";
import type { Dimension, Measure } from "../../../api/types";
import { SLICER_OP_LABELS, type Slicer } from "./types";

// Every mount resolves a chain of scope, catalogue and compatibility requests.
// Under parallel suite load that chain can exceed the default one-second wait;
// no test here waits for something to stay absent.
configure({ asyncUtilTimeout: 10_000 });

vi.mock("../../../api/client", async (original) => ({
  ...(await original<typeof import("../../../api/client")>()),
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {
    get: vi.fn().mockResolvedValue({slug: "model", deployed_version_id: "v1"}),
    list: vi.fn().mockResolvedValue([{id: "budget", display_name: "Budget"}]),
  },
  personasApi: {list: vi.fn().mockResolvedValue([{id: "analyst", name: "Analyst"}])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}])},
  measuresApi: {list: vi.fn()},
  sourcesApi: {list: vi.fn().mockResolvedValue([])},
  scratchpadApi: {list: vi.fn().mockResolvedValue([])},
  glossaryApi: {list: vi.fn().mockResolvedValue([])},
  pivotViewsApi: {list: vi.fn().mockResolvedValue([]), create: vi.fn().mockResolvedValue({})},
  fieldCompatibilityApi: {surface: vi.fn(async (_p, modelId, scope) => ({
    model_id: modelId, deployed_version_id: "v1", measures: ["revenue"], composite_operand_models: {},
    persona_id: scope.personaId, fact_group_id: scope.factGroupId,
  })), get: vi.fn().mockImplementation(async (_p, modelId, scope) => ({
    status: "compatible", measures: {revenue: {compatible_dimension_ids: [], incompatible_dimensions: {}}},
    field_surface: {model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId,
      fact_group_id: scope?.factGroupId, measures: ["revenue"], dimensions: [], hierarchies: []},
  }))},
  queryRouterApiClient: { drillThrough: vi.fn(), execute: vi.fn(), validate: vi.fn().mockResolvedValue({ok: true, errors: [], warnings: []}) },
}));
vi.mock("../../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../../api/hooks")>()),
  useDimensions: vi.fn().mockReturnValue({data: []}),
  useHierarchiesWithLevels: () => ({data: []}),
}));
vi.mock("../../../hooks/useModelTranslations", () => {
  const data: never[] = [];
  return {useModelTranslations: vi.fn(() => ({data})), translatedName: vi.fn(() => "")};
});

import { useDimensions } from "../../../api/hooks";
import { translatedName, useModelTranslations } from "../../../hooks/useModelTranslations";
import api, { queryRouterApiClient, fieldCompatibilityApi, measuresApi, pivotViewsApi, personasApi, factGroupsApi } from "../../../api/client";
import DrillThroughPanel from "./drawer/DrillThroughPanel";
import DrillMiniPanel from "./drawer/DrillMiniPanel";
import SlicerBar from "./controls/SlicerBar";
import { RECORD_COUNT_ID } from "./measureColumns";

const drillThroughMock = queryRouterApiClient.drillThrough as unknown as Mock;
const executeMock = queryRouterApiClient.execute as unknown as Mock;
const revenue = {
  id: "revenue", name: "revenue", display_name: "Revenue",
  default_agg: "sum", measure_type: "standard", is_additive: true,
} as Measure;
const closingBalance: Measure = {
  ...revenue, is_additive: false, semi_additive_behavior: "last_non_empty",
};

function wrap(node: ReactNode) {
  return render(<I18nContext.Provider value={en}>{node}</I18nContext.Provider>);
}

beforeEach(() => {
  localStorage.setItem("tess.systemDefaults.v2", JSON.stringify(browserDefaults));
  drillThroughMock.mockReset();
  executeMock.mockReset();
  vi.mocked(measuresApi.list).mockReset().mockResolvedValue([revenue]);
  vi.mocked(pivotViewsApi.list).mockReset().mockResolvedValue([]);
});

const t = (k: string): string => (en as Record<string, string>)[k] ?? k;

describe("B4: primary drill-through surface (DrillThroughPanel)", () => {
  it("renders the friendly message and hides raw detail until expanded", () => {
    wrap(
      <DrillThroughPanel
        open
        loading={false}
        error={{ message: t("drill.loadFailed"), detail: "raw drill traceback 42" }}
        result={null}
        context={null}
        rowDims={[]}
        colDims={[]}
        pageSize={50}
        hasPrev={false}
        modelId="m1"
        hierarchyId={null}
        hierarchyOptions={[]}
        onClose={vi.fn()}
        onLoadNextPage={vi.fn()}
        onLoadPrevPage={vi.fn()}
        onPageSizeChange={vi.fn()}
        onSelectHierarchy={vi.fn()}
      />,
    );
    expect(screen.getByText(t("drill.loadFailed"))).toBeInTheDocument();
    expect(screen.queryByText("raw drill traceback 42")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /technical details/i }));
    expect(screen.getByText("raw drill traceback 42")).toBeInTheDocument();
  });
});

describe("B4: calculated-measure drill surface (DrillMiniPanel)", () => {
  const measure = {
    id: "m-calc",
    name: "ratio",
    display_name: "Ratio",
    measure_type: "standard",
    default_agg: "SUM",
    is_additive: true,
    format: null,
  } as Measure;
  const coord = {
    rowKey: ["North"],
    colKey: [],
    rowValues: ["North"],
    colValues: [],
    measureValue: 1,
  };

  it("shows the generic drill-failed message with raw error collapsed", async () => {
    drillThroughMock.mockRejectedValueOnce({
      response: { data: { detail: "raw mini drill boom" } },
    });
    wrap(
      <DrillMiniPanel
        measure={measure}
        coord={coord}
        rowDims={[{ id: "d1", name: "region", display_name: "Region" } as Dimension]}
        colDims={[]}
      />,
    );
    expect(await screen.findByText(t("drillMini.failed"))).toBeInTheDocument();
    // Not a pivot-config message, and raw text stays collapsed/unmounted.
    expect(screen.queryByText(t("pivot.loadViewInvalidConfig"))).toBeNull();
    expect(screen.queryByText("raw mini drill boom")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /technical details/i }));
    expect(screen.getByText("raw mini drill boom")).toBeInTheDocument();
  });
});

describe("B4: slicer member-lookup surface (SlicerBar)", () => {
  it("shows the generic lookup-failed message with raw error collapsed", async () => {
    executeMock.mockRejectedValueOnce({
      response: { data: { detail: "raw slicer boom" } },
    });
    const dim = {
      id: "d1",
      name: "region",
      display_name: "Region",
      data_type: "string",
      is_time_dim: false,
    } as Dimension;
    wrap(
      <SlicerBar
        projectId="p1"
        modelId="m1"
        modelSlug="model"
        dimensions={[dim]}
        slicers={[{ dimensionId: "d1", op: "eq", values: [] }]}
        onChange={vi.fn()}
      />,
    );
    // Open the slicer editor (the chip), which triggers the member-lookup query.
    fireEvent.click(screen.getByText(/Region/));
    expect(await screen.findByText(t("slicer.lookupFailed"))).toBeInTheDocument();
    expect(screen.queryByText("raw slicer boom")).toBeNull();
    const toggle = screen.getByRole("button", { name: /technical details/i });
    fireEvent.click(toggle);
    expect(screen.getByText("raw slicer boom")).toBeInTheDocument();
    // executeMock was the lookup that failed.
    expect(executeMock).toHaveBeenCalled();
  });
});
describe("slicer current scope transport", () => {
  const dim = {id: "region", name: "region", display_name: "Region", data_type: "string", is_time_dim: false} as Dimension;
  const scope = {personaId: "analyst", factGroupId: "sales", modelPersonas: {budget: "planner"}, modelFactGroups: {budget: "plan"}, principalKey: "reader", deployedVersionId: "v1"};
  it("selects empty text as a member and clears it separately", async () => {
    executeMock.mockResolvedValue({ rows: [{region: ""}, {region: "(blank)"}] });
    function Editor() {
      const [slicers, setSlicers] = useState<Slicer[]>([{dimensionId: dim.id, op: "eq", values: []}]);
      return <SlicerBar projectId="p" modelId="m" modelSlug="model" dimensions={[dim]}
        slicers={slicers} onChange={setSlicers} />;
    }
    wrap(<Editor />);
    fireEvent.click(screen.getByText(/Region/));
    const input = screen.getByRole("combobox", {name: t("slicer.valueLabel")});
    fireEvent.focus(input);
    fireEvent.mouseDown(input);
    const empty = await screen.findByRole("option", {name: t("pivot.emptyValue")});
    expect(screen.getByRole("option", {name: "(blank)"})).toBeVisible();
    fireEvent.click(empty);
    expect(input).toHaveValue(t("pivot.emptyValue"));
    expect(screen.getByText(`Region ${t("slicerOp.equals")} ${t("pivot.emptyValue")}`)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Clear"));
    expect(input).toHaveValue("");
    expect(screen.getByText(/Region.*\.\.\./)).toBeInTheDocument();
  });
  it.each([
    {op: "eq", selectedValues: [""]},
    {op: "in", selectedValues: ["Online", ""]},
  ] as const)("selects and clears filter-only empty text with $op", ({op, selectedValues}) => {
    const onChange = vi.fn();
    function Editor() {
      const [slicers, setSlicers] = useState<Slicer[]>([{dimensionId: dim.id, op, values: ["Online"]}]);
      return <SlicerBar projectId="p" modelId="m" modelSlug="model" dimensions={[dim]}
        filterOnlyDimensionIds={[dim.id]} slicers={slicers} onChange={(next) => {
          setSlicers(next);
          onChange(next);
        }} />;
    }
    wrap(<Editor />);
    fireEvent.click(screen.getByText(/Region/));
    fireEvent.click(screen.getByRole("button", {name: t("slicer.useEmptyText")}));
    expect(onChange).toHaveBeenLastCalledWith([{dimensionId: dim.id, op, values: selectedValues}]);
    fireEvent.click(screen.getByLabelText("Clear"));
    expect(onChange).toHaveBeenLastCalledWith([{dimensionId: dim.id, op, values: []}]);
    expect(executeMock).not.toHaveBeenCalled();
  });
  /** Bug-18885. Every offered operator has an editor; a list of dates has none. */
  it("does not offer In on a date and keeps a saved list visible until it is changed", async () => {
    const day = {id: "day", name: "day", display_name: "Day", data_type: "timestamp", is_time_dim: true} as Dimension;
    const onChange = vi.fn();
    function Editor() {
      const [slicers, setSlicers] = useState<Slicer[]>([{dimensionId: "day", op: "in", values: ["2024-01-01", "2024-01-31"]}]);
      return <SlicerBar projectId="p" modelId="m" modelSlug="model" dimensions={[day]} slicers={slicers}
        onChange={(next) => { setSlicers(next); onChange(next); }} />;
    }
    wrap(<Editor />);
    fireEvent.click(screen.getByText(/Day/));
    expect(screen.getByLabelText(t("slicer.valuesLabel"))).toHaveValue("2024-01-01, 2024-01-31");
    expect(screen.getByText(t("slicer.dateListReadOnly"))).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", {name: t("slicerOp.equals")}));
    expect(onChange).toHaveBeenLastCalledWith([{dimensionId: "day", op: "eq", values: ["2024-01-01"]}]);
    expect(screen.getByLabelText(t("slicer.dateLabel"))).toHaveValue("2024-01-01");
    fireEvent.mouseDown(screen.getByRole("combobox"));
    await screen.findByRole("option", {name: t("slicerOp.equals")});
    expect(screen.queryByRole("option", {name: t(SLICER_OP_LABELS.in)})).toBeNull();
  });
  it("forwards current scope, discards old members and refuses an unresolved lookup", async () => {
    let finish!: (value: unknown) => void;
    executeMock.mockImplementationOnce(() => new Promise((resolve) => {finish = resolve;}));
    const ui = (ready: boolean) => <I18nContext.Provider value={en}><SlicerBar projectId="p" modelId="m" modelSlug="model" personaId="analyst" dimensions={[dim]} slicers={[{dimensionId: "region", op: "eq", values: []}]} onChange={vi.fn()} scope={scope} scopeReady={ready} /></I18nContext.Provider>;
    const view = render(ui(true));
    fireEvent.click(screen.getByText(/Region/));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(expect.objectContaining({fact_group_id: "sales", model_personas: {budget: "planner"}, model_fact_groups: {budget: "plan"}}), "analyst"));
    view.rerender(ui(false));
    await act(async () => finish({columns: ["region"], rows: [{region: "old member"}]}));
    expect(screen.queryByText("old member")).toBeNull();
    executeMock.mockClear();
    view.rerender(ui(false));
    expect(executeMock).not.toHaveBeenCalled();
  });
});

it("renders published names and aggregation even when the draft catalogue is warm", async () => {
  const actualHooks = await vi.importActual<typeof import("../../../api/hooks")>("../../../api/hooks");
  const actualClient = await vi.importActual<typeof import("../../../api/client")>("../../../api/client");
  const actualTranslations = await vi.importActual<typeof import("../../../hooks/useModelTranslations")>(
    "../../../hooks/useModelTranslations",
  );
  const hookMocks = [vi.mocked(measuresApi.list), vi.mocked(useDimensions),
    vi.mocked(useModelTranslations), vi.mocked(translatedName)] as const;
  const [measureList, draftDimensionsHook, translationsHook, translatedNameMock] =
    hookMocks.map(mock => mock.getMockImplementation());
  vi.mocked(measuresApi.list).mockImplementation(actualClient.measuresApi.list);
  vi.mocked(useDimensions).mockImplementation(actualHooks.useDimensions);
  vi.mocked(useModelTranslations).mockImplementation(actualTranslations.useModelTranslations);
  vi.mocked(translatedName).mockImplementation(actualTranslations.translatedName);
  const published = {id: "revenue", name: "revenue", display_name: "Revenue", default_agg: "sum",
    measure_type: "standard", is_additive: true};
  const draft = {...published, name: "net_revenue", display_name: "Net revenue", default_agg: "avg"};
  const publishedRegion = {id: "region", name: "region", display_name: "Sales region"};
  const draftRegion = {...publishedRegion, name: "territory", display_name: "Sales territory"};
  const filterOnly = {id: "channel", name: "channel", display_name: "Channel"};
  const translation = {entity_type: "measure", entity_id: published.id, field_name: "display_name"};
  const publishedTranslation = {...translation, translated_text: "Chiffre d’affaires"};
  const draftTranslation = {...translation, translated_text: "Chiffre d’affaires net"};
  const filterTranslation = {entity_type: "dimension", entity_id: filterOnly.id,
    field_name: "display_name", translated_text: "Canal"};
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  client.setQueryData(["measures", "p", "m"], [draft]);
  client.setQueryData(["dimensions", "p", "m"], [draftRegion]);
  client.setQueryData(["translations", "p", "m", "fr"], [draftTranslation]);
  const previousAdapter = api.defaults.adapter;
  api.defaults.adapter = async config => {
    const publishedPin = config.params?.get?.("deployed_only") === "true" &&
      config.params.get("expected_deployed_version_id") === "v1";
    const family = config.url!.split("/").at(-1);
    const requestedFilter = config.params?.get?.("filter_dimension_id") === filterOnly.id;
    const data = family === "measures" ? [publishedPin ? published : draft] :
      family === "dimensions" ? [publishedPin ? (requestedFilter ? filterOnly : publishedRegion) : draftRegion] :
      family === "translations" ? (publishedPin
        ? [publishedTranslation, ...(requestedFilter ? [filterTranslation] : [])] : [draftTranslation]) : [];
    return {config, data, status: 200, statusText: "OK", headers: {}};
  };
  let unmount: (() => void) | undefined;
  try {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setDisplayLocale("fr");
    useBuilderStore.getState().setPivotState({
      measureSelections: [{measureId: published.id, agg: ""}], rowDimIds: [publishedRegion.id],
    });
    const filters = encodeURIComponent(JSON.stringify([{dimensionId: filterOnly.id, op: "eq", values: ["Online"]}]));
    ({unmount} = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[`/projects/p/models/m?sl=${filters}`]}>
      <I18nContext.Provider value={en}>
        <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
      </I18nContext.Provider>
    </MemoryRouter></QueryClientProvider>));
    const aggregate = await screen.findByRole("combobox", {name: /Aggregation for Chiffre d’affaires$/i});
    expect(aggregate).toHaveTextContent(t("pivot.agg.as_defined"));
    expect(await screen.findByText(/Sales region/)).toBeInTheDocument();
    expect(screen.queryByText("Sales territory")).toBeNull();
    fireEvent.click(await screen.findByText(/Canal.*Online/));
    const input = screen.getByRole("combobox", {name: t("slicer.valueLabel")});
    fireEvent.change(input, {target: {value: "Retail"}});
    fireEvent.keyDown(input, {key: "Enter"});
    expect(await screen.findByText(/Canal.*Retail/)).toBeInTheDocument();
    expect(executeMock).not.toHaveBeenCalled();
  } finally {
    unmount?.();
    api.defaults.adapter = previousAdapter;
    useBuilderStore.getState().setDisplayLocale(null);
    vi.mocked(measuresApi.list).mockImplementation(measureList as typeof measuresApi.list);
    vi.mocked(useDimensions).mockImplementation(draftDimensionsHook as typeof useDimensions);
    vi.mocked(useModelTranslations).mockImplementation(translationsHook as typeof useModelTranslations);
    vi.mocked(translatedName).mockImplementation(translatedNameMock as typeof translatedName);
  }
});

it("discovers a composite through operand choices and runs with the saved choice after remount", async () => {
  const actualClient = await vi.importActual<typeof import("../../../api/client")>("../../../api/client");
  const originalMeasures = vi.mocked(measuresApi.list).getMockImplementation()!;
  const originalCatalogue = vi.mocked(fieldCompatibilityApi.get).getMockImplementation()!;
  const originalDiscovery = vi.mocked(fieldCompatibilityApi.surface).getMockImplementation()!;
  const originalPersonas = vi.mocked(personasApi.list).getMockImplementation()!;
  const originalGroups = vi.mocked(factGroupsApi.list).getMockImplementation()!;
  const originalAdapter = api.defaults.adapter;
  const hasChoices = (scope: { modelPersonas?: Record<string, string>; modelFactGroups?: Record<string, string> }) =>
    scope.modelPersonas?.budget === "planning" && scope.modelFactGroups?.budget === "plan";
  const composite = {id: "payback", name: "payback", display_name: "Payback", default_agg: "sum",
    measure_type: "composite", is_additive: false};
  vi.mocked(measuresApi.list).mockImplementation(actualClient.measuresApi.list);
  vi.mocked(personasApi.list).mockImplementation(async (project, id, opts) => id === "budget" ? [
    {id: "planning", name: "Planning persona", automatic_selection_allowed: false},
    {id: "finance", name: "Finance persona", automatic_selection_allowed: false},
  ] as never : originalPersonas(project, id, opts));
  vi.mocked(factGroupsApi.list).mockImplementation(async (project, id, signal) => id === "budget" ? [
    {id: "plan", name: "Planning fact"}, {id: "actual", name: "Actual fact"},
  ] as never : originalGroups(project, id, signal));
  vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (...args) => ({
    ...await originalDiscovery(...args),
    measures: args[2].personaId === "analyst" ? ["revenue", "payback"] : ["revenue"],
    composite_operand_models: {payback: ["budget"]},
  }));
  vi.mocked(fieldCompatibilityApi.get).mockImplementation(async (project, id, scope) => {
    const catalogue = await originalCatalogue(project, id, scope);
    if (catalogue.field_surface && scope && hasChoices(scope)) {
      catalogue.field_surface.measures.push(composite.id);
      catalogue.measures = {...catalogue.measures, payback: {compatible_dimension_ids: [], incompatible_dimensions: {}}};
    }
    return catalogue;
  });
  api.defaults.adapter = async config => ({
    config, status: 200, statusText: "OK", headers: {},
    data: config.url?.endsWith("/measures") && config.params.get("model_persona") === "budget:planning" &&
      config.params.get("model_fact_group") === "budget:plan" ? [composite] : [],
  });
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  const mount = () => render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p/models/m"]}>
    <I18nContext.Provider value={en}>
      <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
    </I18nContext.Provider>
  </MemoryRouter></QueryClientProvider>);
  try {
    useBuilderStore.getState().reset();
    const view = mount();
    const operand = await screen.findByRole("combobox", {name: /Persona for Budget/});
    await waitFor(() => expect(operand).not.toHaveAttribute("aria-disabled", "true"));
    act(() => {
      useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst"});
      useBuilderStore.getState().setWorkingSelection("p", "budget", {personaId: "finance"});
    });
    const recover = await screen.findByRole("combobox", {name: /Persona for Budget/});
    expect(recover).toHaveTextContent("Finance persona");
    fireEvent.mouseDown(recover);
    fireEvent.click(await screen.findByRole("option", {name: "Planning persona"}));
    fireEvent.mouseDown(screen.getByRole("combobox", {name: /Fact group for Budget/}));
    fireEvent.click(await screen.findByRole("option", {name: "Planning fact"}));
    fireEvent.click(screen.getByRole("button", {name: "Add measure"}));
    const measure = await screen.findByRole("menuitem", {name: "Payback"});
    expect(measure).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(measure);
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    view.unmount();
    mount();
    expect(await screen.findByRole("combobox", {name: /Persona for Budget/})).toHaveTextContent("Planning persona");
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    executeMock.mockResolvedValue({columns: ["payback__as_defined__0"], rows: [{payback__as_defined__0: 12}],
      trace: {steps: []}, route_type: "composite"});
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(
      expect.objectContaining({model_personas: {budget: "planning"}, model_fact_groups: {budget: "plan"}}),
      "analyst", expect.any(AbortSignal),
    ));
  } finally {
    vi.mocked(measuresApi.list).mockImplementation(originalMeasures);
    vi.mocked(fieldCompatibilityApi.get).mockImplementation(originalCatalogue);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(originalDiscovery);
    vi.mocked(personasApi.list).mockImplementation(originalPersonas);
    vi.mocked(factGroupsApi.list).mockImplementation(originalGroups);
    api.defaults.adapter = originalAdapter;
  }
});

describe("drill drawer current verdict callbacks", () => {
  it("does not page, select a hierarchy or drill a row when current scope is unavailable", async () => {
    const next = vi.fn(), prev = vi.fn(), size = vi.fn(), hierarchy = vi.fn(), row = vi.fn();
    const result = {columns: ["region"], rows: [{region: "North"}, {region: null}], page: {has_more: true},
      hierarchy_path: [], drill_mode: "hierarchy", drillable_hierarchies: [{hierarchy_id: "geo"}],
      drill_dimension: {name: "region", display_name: "Region"}};
    const ui = (ready: boolean) => <I18nContext.Provider value={en}>
      <DrillThroughPanel open loading={false} error={null} context={{measure: {id: "amount", name: "amount", display_name: "Amount"} as Measure,
          coord: {rowKey: [], colKey: [], rowValues: [], colValues: [], measureValue: 1}} as never} result={result as never}
        rowDims={[]} colDims={[]} pageSize={50} hasPrev modelId="model" hierarchyId="geo"
        hierarchyOptions={[]} scopeReady={ready} disabledHierarchyReasons={{geo: "Excluded"}}
        onClose={vi.fn()} onLoadNextPage={next} onLoadPrevPage={prev} onPageSizeChange={size}
        onSelectHierarchy={hierarchy} onDrillRow={row} />
    </I18nContext.Provider>;
    const view = render(ui(false));
    expect(screen.getByRole("columnheader", {name: "Region"})).toBeInTheDocument();
    expect(screen.getByRole("cell", {name: t("pivot.nullValue")})).toBeInTheDocument();
    const nextButton = screen.getByRole("button", {name: t("drill.next")});
    const prevButton = screen.getByRole("button", {name: t("drill.prev")});
    expect(nextButton).toBeDisabled();
    expect(prevButton).toBeDisabled();
    expect(screen.getByRole("combobox")).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(nextButton);
    fireEvent.click(prevButton);
    fireEvent.click(screen.getByText("North"));
    expect(next).not.toHaveBeenCalled();
    expect(prev).not.toHaveBeenCalled();
    expect(size).not.toHaveBeenCalled();
    expect(hierarchy).not.toHaveBeenCalled();
    expect(row).not.toHaveBeenCalled();
    view.rerender(ui(true));
    fireEvent.click(screen.getByRole("button", {name: t("drill.next")}));
    expect(next).toHaveBeenCalled();
    fireEvent.click(screen.getByText("North"));
    expect(row).not.toHaveBeenCalled();
  });
});
describe("pivot parent current scope", () => {
  it("executes the actual selection under current persona/group and discards late results", async () => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setPivotState({measureSelections: [{measureId: "revenue", agg: ""}]});
    let finish!: (value: any) => void;
    executeMock.mockImplementationOnce(() => new Promise((resolve) => {finish = resolve;}));
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p/models/m"]}><I18nContext.Provider value={en}>
      <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
    </I18nContext.Provider></MemoryRouter></QueryClientProvider>);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(expect.objectContaining({model_id: "m", fact_group_id: "sales"}), "analyst", expect.any(AbortSignal)));
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "cost"}));
    await act(async () => finish({columns: ["revenue"], rows: [{revenue: 424242}], trace: {steps: []}, route: "source"}));
    expect(screen.queryByText("424,242")).toBeNull();
    expect(useBuilderStore.getState().pivotState.executeResult).toBeNull();
    executeMock.mockClear();
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "deleted"}));
    expect(screen.getByRole("button", {name: "Run"})).toBeDisabled();
    expect(executeMock).not.toHaveBeenCalled();
  });
});
describe("pivot consumes current catalogue and query owner", () => {
  function renderPivot(search = "", messages: Record<string, string> = en) {
    useBuilderStore.getState().reset();
    if (!search) {
      useBuilderStore.getState().setPivotState({measureSelections: [{measureId: "revenue", agg: ""}]});
    }
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p/models/m" + search]}><I18nContext.Provider value={messages}>
      <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
    </I18nContext.Provider></MemoryRouter></QueryClientProvider>);
    return client;
  }

  it("says beside the route when row security narrowed the result", async () => {
    // Owner decision Phase 3 Q5 (Bug-14004).
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as never);
    executeMock.mockResolvedValueOnce({columns: ["revenue"], rows: [{revenue: 5}], rows_returned: 1,
      execution_ms: 1, bytes_processed: 0, route_type: "source", trace: {steps: []},
      security_rules_applied: ["region-rule"], narrowed_by_row_security: true});
    renderPivot();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).toBeEnabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    expect(await screen.findByText(t("pivot.rowSecurityNarrowed"))).toBeInTheDocument();
  });

  it("retries a failed catalogue before reviewing a legacy shared view's aggregations", async () => {
    const view = {
      id: "legacy", name: "Shared balances", measure_id: "revenue",
      row_dim_ids: [], col_dim_ids: [], is_shared: true,
      config: {configVersion: 2, measureSelections: [
        {measureId: "revenue", agg: "SUM"}, {measureId: "revenue", agg: "SUM"},
      ]},
    } as never;
    vi.mocked(pivotViewsApi.list).mockImplementation(async (_project, _model, scope) =>
      scope?.personaId === "analyst" && scope.factGroupId === "sales" ? [view] : []);
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as never);
    executeMock.mockResolvedValueOnce({columns: ["revenue__as_defined__0"], rows: [],
      rows_returned: 0, execution_ms: 1, route_type: "source"});
    const client = renderPivot();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).toBeEnabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    fireEvent.click(await screen.findByRole("button", {name: t("pivot.savedViews")}));
    executeMock.mockClear();
    vi.mocked(measuresApi.list)
      .mockRejectedValueOnce(new Error("Catalogue unavailable"))
      .mockResolvedValue([closingBalance]);
    await act(async () => {
      await client.refetchQueries({queryKey: ["measures", "p", "m"], type: "active"});
    });
    fireEvent.click(await screen.findByText("Shared balances"));
    expect(await screen.findByRole("dialog", {name: "Review saved aggregations"})).toBeInTheDocument();
    expect(screen.queryByRole("combobox", {name: /Revenue \(column 2\)/})).toBeNull();
    expect(await screen.findByText("Could not load the measures needed to open this pivot.")).toBeInTheDocument();
    expect(screen.getByText("Run").closest("button")).toBeDisabled();
    expect(executeMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name: t("common.retry")}));
    expect(await screen.findByRole("dialog", {name: "Review saved aggregations"})).toBeInTheDocument();
    expect(screen.getByText("Run").closest("button")).toBeDisabled();
    expect(executeMock).not.toHaveBeenCalled();
    fireEvent.mouseDown(await screen.findByRole("combobox", {name: /Revenue \(column 2\)/}));
    fireEvent.click(await screen.findByRole("option", {name: "SUM"}));
    fireEvent.click(screen.getByRole("button", {name: "Confirm aggregations"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(expect.objectContaining({
      raw_query: expect.stringContaining('"revenue" AS "revenue__as_defined__0", SUM("revenue") AS "revenue__sum__1"'),
    }), "analyst", expect.any(AbortSignal)));
  });

  it("keeps a legacy link blocked until every saved measure is resolved and reviewed", async () => {
    const loadSalesMeasures = vi.fn<() => Promise<Measure[]>>()
      .mockRejectedValueOnce(new Error("Catalogue unavailable"))
      .mockResolvedValueOnce([])
      .mockResolvedValue([closingBalance]);
    vi.mocked(measuresApi.list).mockImplementation(async (_project, _model, _signal, scope) =>
      scope?.personaId === "analyst" && scope.factGroupId === "sales" ? loadSalesMeasures() : [revenue]);
    const selections = [{measureId: RECORD_COUNT_ID, agg: "COUNT"}, {measureId: "revenue", agg: "SUM"}];
    renderPivot("?ms=" + encodeURIComponent(JSON.stringify(selections)));
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    expect(await screen.findByText("Could not load the measures needed to open this pivot.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", {name: t("common.retry")}));
    expect(await screen.findByText("Some measures in this pivot are unavailable.")).toBeInTheDocument();
    expect(screen.getByText("Run").closest("button")).toBeDisabled();
    expect(executeMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", {name: t("common.retry")}));
    const confirm = await screen.findByRole("button", {name: "Confirm aggregations"});
    expect(screen.getByText("Run").closest("button")).toBeDisabled();
    fireEvent.click(confirm);
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).toBeEnabled());
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as never);
    executeMock.mockResolvedValueOnce({columns: ["__record_count____count__0", "revenue__as_defined__1"], rows: [],
      rows_returned: 0, execution_ms: 1, route_type: "source"});
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(expect.objectContaining({
      raw_query: expect.stringContaining('COUNT(*) AS "__record_count____count__0", "revenue" AS "revenue__as_defined__1"'),
    }), "analyst", expect.any(AbortSignal)));
  });

  it("keeps a restored excluded measure visible, disables actual run, and re-enables on an eligible group", async () => {
    vi.mocked(fieldCompatibilityApi.get).mockImplementation(async (_p, modelId, scope) => ({
      status: "compatible", measures: {revenue: {compatible_dimension_ids: [], incompatible_dimensions: {}}},
      field_surface: {model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId,
        fact_group_id: scope?.factGroupId, measures: scope?.factGroupId === "cost" ? [] : ["revenue"], dimensions: [], hierarchies: []},
    } as any));
    renderPivot();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "cost"}));
    await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenCalledWith("p", "m", expect.objectContaining({factGroupId: "cost"})));
    // The cost scope's catalogue loads after the compatibility request; wait for
    // the settled panel rather than asserting while it still reports "waiting".
    expect(await screen.findByText("Revenue")).toBeInTheDocument();
    expect(screen.getByRole("button", {name: "Run"})).toBeDisabled();
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    expect(executeMock).not.toHaveBeenCalled();
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
  });

  it("does not execute a scoped pivot after owner refusal or a stale positive preflight", async () => {
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: false, errors: ["Group conflict"], warnings: []} as any);
    renderPivot();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(screen.getByText("Group conflict")).toBeInTheDocument());
    expect(executeMock).not.toHaveBeenCalled();
    let finish!: (result: any) => void;
    vi.mocked(queryRouterApiClient.validate).mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(finish).toBeDefined());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "cost"}));
    await act(async () => finish({ok: true, errors: [], warnings: []}));
    expect(executeMock).not.toHaveBeenCalled();
  });

  it("pluralizes row and column dimension counts independently in saved pivot views", async () => {
    const views = [
      { id: "v11", name: "One by one", measure_id: "revenue", row_dim_ids: ["r1"], col_dim_ids: ["c1"], is_shared: false, is_owner: true, can_edit: true, config: {} },
      { id: "v12", name: "One by two", measure_id: "revenue", row_dim_ids: ["r1"], col_dim_ids: ["c1", "c2"], is_shared: false, is_owner: true, can_edit: true, config: {} },
      { id: "v21", name: "Two by one", measure_id: "revenue", row_dim_ids: ["r1", "r2"], col_dim_ids: ["c1"], is_shared: false, is_owner: true, can_edit: true, config: {} },
    ] as never[];
    vi.mocked(pivotViewsApi.list).mockResolvedValue(views as never);
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as never);
    executeMock.mockResolvedValueOnce({columns: ["revenue__as_defined__0"], rows: [],
      rows_returned: 0, execution_ms: 1, route_type: "source"});
    renderPivot();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).toBeEnabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    fireEvent.click(await screen.findByRole("button", {name: t("pivot.savedViews")}));
    expect(await screen.findByText("1 row, 1 col")).toBeInTheDocument();
    expect(screen.getByText("1 row, 2 cols")).toBeInTheDocument();
    expect(screen.getByText("2 rows, 1 col")).toBeInTheDocument();
  });

  it("preserves localized saved pivot row and column counts under a loaded preview locale", async () => {
    const deMessages = await loadLocale("de");
    const views = [
      { id: "v12", name: "One by two", measure_id: "revenue", row_dim_ids: ["r1"], col_dim_ids: ["c1", "c2"], is_shared: false, is_owner: true, can_edit: true, config: {} },
      { id: "v21", name: "Two by one", measure_id: "revenue", row_dim_ids: ["r1", "r2"], col_dim_ids: ["c1"], is_shared: false, is_owner: true, can_edit: true, config: {} },
    ] as never[];
    vi.mocked(pivotViewsApi.list).mockResolvedValue(views as never);
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as never);
    executeMock.mockResolvedValueOnce({columns: ["revenue__as_defined__0"], rows: [],
      rows_returned: 0, execution_ms: 1, route_type: "source"});
    renderPivot("", deMessages);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: deMessages["pickerBar.run"]})).toBeEnabled());
    fireEvent.click(screen.getByRole("button", {name: deMessages["pickerBar.run"]}));
    fireEvent.click(await screen.findByRole("button", {name: deMessages["pivot.savedViews"]}));
    expect(await screen.findByText("1 Zeile, 2 Spalten")).toBeInTheDocument();
    expect(screen.getByText("2 Zeilen, 1 Spalte")).toBeInTheDocument();
  });
});

describe("pivot cell cap bounds the transfer (Bug-8138)", () => {
  it.each([
    { truncated: true, limit: browserDefaults.pivotMaxCells, message: /more than 12,345 cells/ },
    { truncated: false, limit: 1, message: /would render 2 cells, above the limit of 1/ },
  ])("refuses excess cells across measures with truncated=$truncated", async ({ truncated, limit, message }) => {
    const current = defaults.getSystemDefaults()!;
    const settings = vi.spyOn(defaults, "getSystemDefaults").mockReturnValue({...current, pivotMaxCells: limit});
    onTestFinished(() => { settings.mockRestore(); });
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setPivotState({measureSelections: [
      {measureId: RECORD_COUNT_ID, agg: "COUNT"}, {measureId: "revenue", agg: ""},
    ]});
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as any);
    executeMock.mockResolvedValueOnce({columns: ["__record_count____count__0", "revenue__as_defined__1"],
      rows: [{__record_count____count__0: 7, revenue__as_defined__1: 424242}], trace: {steps: []},
      route: "source", truncated, row_limit: limit});
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p/models/m"]}><I18nContext.Provider value={en}>
      <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
    </I18nContext.Provider></MemoryRouter></QueryClientProvider>);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(executeMock).toHaveBeenCalledWith(
      expect.objectContaining({row_limit: limit}), "analyst", expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByText(message)).toBeInTheDocument());
    expect(screen.queryByText("424,242")).toBeNull();
  });
});
describe("saved hidden WHERE owner verdict", () => {
  const hidden = {id: "hidden-year", name: "hidden_year", display_name: "Hidden Year",
    is_hidden: true, data_type: "string", is_time_dim: false} as Dimension;

  it("retains an allowed saved hidden filter, never offers it in discovery and cannot run a stale verdict", async () => {
    useBuilderStore.getState().reset();
    useBuilderStore.getState().setPivotState({measureSelections: [{measureId: "revenue", agg: ""}]});
    vi.mocked(useDimensions).mockReturnValue({data: [hidden]} as never);
    vi.mocked(fieldCompatibilityApi.get).mockImplementation(async (_p, modelId, scope) => ({
      status: "incompatible",
      measures: {revenue: {compatible_dimension_ids: [],
        incompatible_dimensions: {[hidden.id]: {code: "HIDDEN_FIELD_UNAVAILABLE", message: "Curated projection only"}}}},
      field_surface: {model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId,
        fact_group_id: scope?.factGroupId, measures: ["revenue"], dimensions: [], hierarchies: [],
        filter_dimensions: scope?.factGroupId === "sales" ? [hidden.id] : []},
    } as any));
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/projects/p/models/m?sl=" + encodeURIComponent(JSON.stringify([{dimensionId: hidden.id, op: "eq", values: ["2024"]}]))]}><I18nContext.Provider value={en}>
      <Routes><Route path="/projects/:projectId/models/:modelId" element={<MeasureQueryPanel />} /></Routes>
    </I18nContext.Provider></MemoryRouter></QueryClientProvider>);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run"})).not.toBeDisabled());
    expect(screen.getByText(/Hidden Year.*2024/)).toBeInTheDocument();
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true, errors: [], warnings: []} as any);
    executeMock.mockResolvedValueOnce({columns: ["revenue"], rows: [{revenue: 42}], trace: {steps: []}, route: "source"});
    fireEvent.click(screen.getByRole("button", {name: "Run"}));
    await waitFor(() => expect(screen.getByRole("button", {name: t("pivot.savedViews")})).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", {name: t("pivot.savedViews")}));
    fireEvent.change(screen.getByLabelText(t("pivot.newViewName")), {target: {value: "Hidden filter view"}});
    executeMock.mockClear();
    let finish!: (value: any) => void;
    vi.mocked(queryRouterApiClient.validate).mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
    fireEvent.click(screen.getByText("Run").closest("button")!);
    await waitFor(() => expect(finish).toBeDefined());
    expect(vi.mocked(queryRouterApiClient.validate).mock.calls.at(-1)).toEqual([
      expect.objectContaining({model_id: "m", fact_group_id: "sales"}),
      "analyst",
    ]);
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "cost"}));
    await act(async () => finish({ok: true, errors: [], warnings: []}));
    const save = screen.getByRole("button", {name: t("pivot.saveButton")});
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(executeMock).not.toHaveBeenCalled();
    expect(screen.getByText("Run").closest("button")!).toBeDisabled();
    expect(screen.getByText(/Hidden Year.*2024/)).toBeInTheDocument();
    expect(pivotViewsApi.create).not.toHaveBeenCalled();
    vi.mocked(useDimensions).mockReturnValue({data: []} as never);
  });

  it("omits hidden add choices even unscoped, while a retained filter uses its separate current verdict", async () => {
    const change = vi.fn();
    const visible = {id: "region", name: "region", display_name: "Region"} as Dimension;
    const ui = (ready: boolean) => <I18nContext.Provider value={en}>
      <SlicerBar projectId="p" modelId="m" modelSlug="model" dimensions={[hidden, visible]}
        slicers={[{dimensionId: hidden.id, op: "is_not_null", values: []}]}
        scopeReady={ready} disabledReasons={{}} pickerDisabledReasons={{[hidden.id]: "Not a catalogue field"}}
        onChange={change} />
    </I18nContext.Provider>;
    const view = render(ui(true));
    fireEvent.click(screen.getByRole("button", {name: t("slicer.addFilter")}));
    expect(screen.getByRole("menuitem", {name: "Region"})).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", {name: "Hidden Year"})).toBeNull();
    fireEvent.keyDown(screen.getByRole("menu"), {key: "Escape"});
    fireEvent.click(screen.getByText(/Hidden Year/));
    expect(screen.getByRole("combobox")).not.toHaveAttribute("aria-disabled", "true");
    view.rerender(ui(false));
    expect(screen.getByRole("combobox")).toHaveAttribute("aria-disabled", "true");
    expect(change).not.toHaveBeenCalled();
    expect(executeMock).not.toHaveBeenCalled();
  });
});
