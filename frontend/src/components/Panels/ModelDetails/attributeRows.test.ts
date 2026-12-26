// @vitest-environment jsdom
import { describe, it, expect, vi } from "vitest";
import { createElement } from "react";
import { act, configure, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useBuilderStore } from "../../../store/builderStore";
import { queryRouterApiClient, fieldCompatibilityApi, glossaryApi } from "../../../api/client";
import ModelTab from "./ModelTab";
vi.mock("../../../api/client", async (original) => ({
  ...(await original<typeof import("../../../api/client")>()),
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {get: vi.fn().mockResolvedValue({slug: "model", deployed_version_id: "v1"})},
  personasApi: {list: vi.fn().mockResolvedValue([{id: "analyst", name: "Analyst", included_dimension_ids: ["region"], included_measure_ids: [], included_hierarchy_ids: []}])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}])},
  glossaryApi: {list: vi.fn().mockResolvedValue([])},
  fieldCompatibilityApi: {get: vi.fn().mockImplementation(async (_p, modelId, scope) => ({
    field_surface: {model_id: modelId, deployed_version_id: "v1", persona_id: scope?.personaId,
      fact_group_id: scope?.factGroupId, dimensions: ["region"], measures: [], columns: [], user_defined_attributes: ["computed"]},
  }))},
  queryRouterApiClient: {explain: vi.fn().mockResolvedValue({rewritten_query: null})},
}));
vi.mock("../../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../../api/hooks")>()),
  useDimensions: () => ({data: [{id: "region", name: "region"}]}),
  useMeasures: () => ({data: []}),
  useSources: () => ({data: []}),
  useAllModelTables: () => ({data: [{id: "t1", display_name: "Orders"}]}),
  useHierarchiesWithLevels: () => ({data: []}),
}));
import {
  buildAttributeRows,
  buildGlossaryIndex,
  buildModelSelectSql,
  rowsToCsv,
  rowsToJson,
  rowsToText,
  rowsToXlsx,
  selectableColumnNames,
  type AttributeRow,
  type ExportLabels,
} from "./attributeRows";
import ExcelJS from "exceljs";

async function blobToArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") {
    return blob.arrayBuffer();
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });
}
import type { TableAttribute, ModelTable } from "../../../api/types_domains/sources_schema";
import type { Dimension, Measure } from "../../../api/types_domains/dimensions";
import type { GlossaryEntry } from "../../../api/types_domains/aggregates_pockets";

function table(id: string, display: string): ModelTable {
  return {
    id,
    model_id: "m",
    source_id: "s",
    table_type: "table",
    physical_name: id,
    alias: id,
    display_name: display,
    row_count_estimate: null,
    last_stats_at: null,
    created_at: "",
    updated_at: "",
  };
}

function physical(id: string, name: string, over: Partial<TableAttribute> = {}): TableAttribute {
  return {
    kind: "physical",
    id,
    table_id: "t1",
    name,
    display_name: name,
    description: null,
    data_type: "varchar",
    is_user_defined: false,
    expression: null,
    validated: null,
    validation_error: null,
    ...over,
  };
}

function uda(id: string, name: string, expression: string): TableAttribute {
  return {
    kind: "user_defined",
    id,
    table_id: "t1",
    name,
    display_name: name,
    description: null,
    data_type: "numeric",
    is_user_defined: true,
    expression,
    validated: true,
    validation_error: null,
  };
}

const labels: ExportLabels = {
  headers: ["#", "Attribute", "Data type", "Display", "Description", "Type", "Source", "Formula"],
  kindPhysical: "Physical",
  kindUda: "UDA",
};

function glossaryEntry(definition: string, overrides: Partial<GlossaryEntry> = {}): GlossaryEntry {
  return {
    id: "entry",
    model_id: "m",
    term: "Business term",
    definition,
    source: "user",
    status: "approved",
    version: 1,
    created_at: "",
    updated_at: "",
    synonyms: [],
    attachments: [{ id: "link", entry_id: "entry", target_type: "column", target_id: "col_a" }],
    ...overrides,
  };
}

describe("buildAttributeRows", () => {
  it("uses column links even when names collide and exports the same descriptions", () => {
    const tables = [table("t1", "Orders"), table("t2", "Returns")];
    const attributesByTable = new Map([
      ["t1", [physical("col_a", "amount"), uda("uda_x", "margin", "price - cost")]],
      ["t2", [physical("col_b", "amount", { table_id: "t2", description: "Returned amount" })]],
    ]);
    const glossaryByColumnId = buildGlossaryIndex([
      glossaryEntry("Unrelated amount", { term: "amount", attachments: [] }),
      glossaryEntry("Semantic amount", {
        attachments: [{ id: "measure-link", entry_id: "entry", target_type: "measure", target_id: "col_a" }],
      }),
      glossaryEntry("Order amount"),
    ]);
    const rows = buildAttributeRows({ tables, attributesByTable, glossaryByColumnId });
    expect(rows).toHaveLength(3);
    expect(rows[0]).toMatchObject({
      index: 1,
      name: "amount",
      kind: "physical",
      description: "Order amount",
      sourceTable: "Orders",
      formula: "",
    });
    expect(rows[1]).toMatchObject({
      index: 2,
      name: "margin",
      kind: "user_defined",
      formula: "price - cost",
    });
    expect(JSON.parse(rowsToJson(rows, labels)).map((row: { description: string }) => row.description))
      .toEqual(["Order amount", "", "Returned amount"]);
  });

  it("de-duplicates repeated names", () => {
    const dims = [
      { id: "a", name: "dup", is_hidden: false },
      { id: "b", name: "dup", is_hidden: false },
    ] as Dimension[];
    expect(selectableColumnNames({ dimensions: dims, measures: [] })).toEqual([
      "dup",
    ]);
  });
});

describe("buildModelSelectSql", () => {
  it("builds a quoted SELECT over the queryable columns", () => {
    expect(buildModelSelectSql("sales", ["region", "revenue"])).toBe(
      'SELECT "region", "revenue" FROM "sales"',
    );
  });

  it("escapes embedded double quotes and returns empty when there is nothing to select", () => {
    expect(buildModelSelectSql("s", [])).toBe("");
    expect(buildModelSelectSql("", ["a"])).toBe("");
    expect(buildModelSelectSql('we"ird', ['c"ol'])).toBe('SELECT "c""ol" FROM "we""ird"');
  });
});

// ModelTab resolves the principal and model scope before requesting an explain.
// Under parallel load these renders can exceed Testing Library's one-second default.
configure({ asyncUtilTimeout: 10_000 });

function renderModelTab(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(createElement(QueryClientProvider, { client },
    createElement(MemoryRouter, { initialEntries: ["/projects/p/models/m"] },
      createElement(Routes, null, createElement(Route, {
        path: "/projects/:projectId/models/:modelId",
        element: createElement(ModelTab),
      })),
    ),
  ));
}

describe("ModelTab current explain scope", () => {
  it("labels a refused explain as logical SQL and shows the router message", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(queryRouterApiClient.explain).mockRejectedValueOnce({
      response: { data: { detail: { message: "This persona cannot query the model." } } },
    });
    renderModelTab();

    expect(await screen.findByText("This persona cannot query the model.")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Logical model SELECT statement" })).toHaveValue('SELECT "region" FROM "model"');
    expect(screen.queryByRole("textbox", { name: "Source SELECT statement" })).toBeNull();
  });

  it("displays and copies the source SQL exactly as the router returned it", async () => {
    useBuilderStore.getState().reset();
    const user = userEvent.setup();
    const sql = 'SELECT "Days On Hand", \'a  from  b\'\nFROM "Ship From"';
    vi.mocked(queryRouterApiClient.explain).mockResolvedValueOnce({
      route_type: "source", rewritten_query: sql,
    } as Awaited<ReturnType<typeof queryRouterApiClient.explain>>);
    renderModelTab();

    expect(await screen.findByRole("textbox", { name: "Source SELECT statement" })).toHaveValue(sql);
    await user.click(screen.getByRole("button", { name: /copy.*select/i }));
    expect(await navigator.clipboard.readText()).toBe(sql);
  });

  it("uses shared group and persona for auto explain and refuses stale selections", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(queryRouterApiClient.explain).mockClear();
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    renderModelTab(client);
    await waitFor(() => expect(queryRouterApiClient.explain).toHaveBeenCalled());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(queryRouterApiClient.explain).toHaveBeenLastCalledWith(expect.objectContaining({model_id: "m", fact_group_id: "sales"}), "analyst"));
    await waitFor(() => expect(glossaryApi.list).toHaveBeenLastCalledWith("p", "m", "approved", {
      scope: expect.objectContaining({ personaId: "analyst", factGroupId: "sales" }),
    }));
    vi.mocked(queryRouterApiClient.explain).mockClear();
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "deleted"}));
    expect(queryRouterApiClient.explain).not.toHaveBeenCalled();
  });
});
describe("ModelTab consumes declared field identities", () => {
  it("keeps inspected physical/UDA rows with identical captions and dims only the server-excluded ID", async () => {
    useBuilderStore.getState().reset();
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    client.setQueryData(["allModelTables", "p", "m", []], [{
      table: table("t1", "Orders"), attributes: [
        {...physical("physical", "physical_name"), display_name: "Same caption"},
        {...uda("computed", "computed_name", "physical_name + 1"), display_name: "Same caption"},
      ],
    }]);
    renderModelTab(client);
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {personaId: "analyst", factGroupId: "sales"}));
    await waitFor(() => expect(fieldCompatibilityApi.get).toHaveBeenCalledWith("p", "m", expect.objectContaining({factGroupId: "sales"})));
    await waitFor(() => expect(screen.getByText("computed_name").closest("tr")).toHaveAttribute("aria-disabled", "false"));
    expect(screen.getByText("physical_name").closest("tr")).toHaveAttribute("aria-disabled", "true");
    vi.mocked(queryRouterApiClient.explain).mockClear();
    vi.mocked(fieldCompatibilityApi.get).mockRejectedValueOnce(new Error("Metadata unavailable"));
    act(() => useBuilderStore.getState().setWorkingSelection("p", "m", {factGroupId: "cost"}));
    await waitFor(() => expect(screen.getByText("computed_name").closest("tr")).toHaveAttribute("aria-disabled", "true"));
    expect(queryRouterApiClient.explain).not.toHaveBeenCalled();
  });
});
