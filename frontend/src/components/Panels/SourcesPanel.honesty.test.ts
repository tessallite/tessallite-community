// @vitest-environment jsdom
/**
 * F-014-05 / F-014-06 / G-014-02: Sources panel honesty helpers.
 *
 * Truncation is a flag, never a selectable table. Classify-add persists
 * profiled is_nullable instead of hardcoding true.
 */
import { describe, it, expect, vi } from "vitest";
import { createElement } from "react";
import { I18nContext, loadLocale } from "../../i18n";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useBuilderStore } from "../../store/builderStore";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DataPreviewPanel from "../Builder/DataPreviewPanel";
import { connectionsApi, modelTablesApi, optimizerApiClient, tableAttributesApi } from "../../api/client";
vi.mock("../../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/client")>();
  return { ...actual, modelTablesApi: { ...actual.modelTablesApi, preview: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn(),
    profile: vi.fn() },
    connectionsApi: { ...actual.connectionsApi, discoverTables: vi.fn(), profileTables: vi.fn() },
    tableAttributesApi: { ...actual.tableAttributesApi, syncColumns: vi.fn() },
    optimizerApiClient: { ...actual.optimizerApiClient, refreshSourceStatistics: vi.fn() } };
});
vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useSources: () => ({ data: [{
    id: "s", display_name: "Sales", source_type: "bigquery", project_connection_id: "c",
    config: { dataset: "analytics-prod.sales" },
  }] }),
  useConnections: () => ({ data: [] }),
  useTargetAvailability: () => ({ scoped: false, contextKey: "draft", allows: () => true,
    reason: () => undefined, assertAvailable: () => {}, assertCurrent: () => {} }),
}));
vi.mock("../Confirm", () => ({ useConfirm: () => vi.fn().mockResolvedValue(true) }));
vi.mock("react-router-dom", async (original) => ({
  ...await original<typeof import("react-router-dom")>(),
  useParams: () => ({ projectId: "p", modelId: "m" }),
}));
vi.mock("./TargetPanel", () => ({ default: () => null }));
vi.mock("./AliasMapDialog", () => ({ default: () => null }));
import SourcesPanel, {
  SourceTables,
  classifiedColumnsToSyncPayload,
  formatProfileCount,
  isTruncationMarker,
  normalizeDiscoverTablesResponse,
  selectableDiscoveredTables,
} from "./SourcesPanel";

describe("F-014-05 catalogue truncation", () => {
  it("strips the sentinel row and surfaces truncated=true", () => {
    const payload = normalizeDiscoverTablesResponse([
      { schema: "public", table: "orders", type: "BASE TABLE" },
      { schema: "__tessallite__", table: "__truncated__", type: "NOTICE" },
    ]);
    expect(payload.truncated).toBe(true);
    expect(payload.tables).toEqual([
      { schema: "public", table: "orders", type: "BASE TABLE" },
    ]);
    expect(payload.tables.some(isTruncationMarker)).toBe(false);
  });

  it("keeps a real public.__truncated__ BASE TABLE selectable (Bug-9290)", () => {
    const payload = normalizeDiscoverTablesResponse([
      { schema: "public", table: "__truncated__", type: "BASE TABLE" },
    ]);
    expect(payload.truncated).toBe(false);
    expect(payload.tables).toEqual([
      { schema: "public", table: "__truncated__", type: "BASE TABLE" },
    ]);
    expect(isTruncationMarker(payload.tables[0])).toBe(false);
    expect(selectableDiscoveredTables(payload.tables)).toHaveLength(1);
  });

  it("honours a structured truncated flag", () => {
    const payload = normalizeDiscoverTablesResponse({
      tables: [{ schema: "sales", table: "invoices", type: "BASE TABLE" }],
      truncated: true,
    });
    expect(payload.truncated).toBe(true);
    expect(selectableDiscoveredTables(payload.tables)).toHaveLength(1);
  });

  it("flags truncation from a sentinel inside the dict payload's tables (Bug-9291/9292)", () => {
    // The dict branch used to read only Boolean(data.truncated), missing a
    // sentinel row carried inside `tables` when the explicit flag was absent.
    const payload = normalizeDiscoverTablesResponse({
      tables: [
        { schema: "sales", table: "invoices", type: "BASE TABLE" },
        { schema: "__tessallite__", table: "__truncated__", type: "NOTICE" },
      ],
    } as never);
    expect(payload.truncated).toBe(true);
    expect(selectableDiscoveredTables(payload.tables)).toHaveLength(1);
  });
});

describe("F-014-06 classify-add nullability", () => {
  it("keeps profiled is_nullable instead of hardcoding true", () => {
    const payload = classifiedColumnsToSyncPayload([
      { column_name: "id", data_type: "bigint", is_nullable: false, is_primary_key: true },
      { column_name: "note", data_type: "text", is_nullable: true },
    ]);
    expect(payload[0].is_nullable).toBe(false);
    expect(payload[1].is_nullable).toBe(true);
    expect(payload.every((c) => c.is_nullable === true)).toBe(false);
  });
});
describe("raw source preview", () => {
  function previewView(beforeQuery?: () => void) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 0 } } });
    return (contextKey: string) => createElement(QueryClientProvider, { client },
      createElement(DataPreviewPanel, { open: true, onClose: () => {}, projectId: "p", modelId: "m",
        tableId: "t", tableName: "Orders", contextKey, beforeQuery }));
  }

  it.each([
    [422, "This query would exceed the query-cost limit set on the model's source connection. Try a narrower query, a smaller date range, or fewer columns, or ask an administrator to raise the connection's limit."],
    [502, "A dataset this query reads is stored in a different location from the one the model's source connection runs queries in. Set the connection's location to the dataset's location."],
  ])("explains a %i refusal without retrying the unchanged preview", async (status, detail) => {
    const api = vi.mocked(modelTablesApi.preview).mockReset();
    api.mockRejectedValueOnce({ response: { status, data: { detail } } });
    render(previewView()("draft"));
    expect(await screen.findByRole("alert")).toHaveTextContent(detail);
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
    expect(api).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["transport failure", new Error("Network Error"), "Failed to load preview."],
    ["temporary failure", { response: { status: 503, data: { detail: "Try again shortly." } } }, "Try again shortly."],
  ] as const)("offers a working retry after a %s", async (_, error, message) => {
    const api = vi.mocked(modelTablesApi.preview).mockReset();
    api.mockRejectedValue(error);
    render(previewView()("draft"));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    api.mockResolvedValueOnce({ columns: ["name"], rows: [{ name: "Recovered order" }],
      page: 0, page_size: 50, has_more: false, total_rows: 1 });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Recovered order")).toBeInTheDocument();
  });


  it("discards an old page and makes no raw read when the forwarded current guard refuses", async () => {
    const api = vi.mocked(modelTablesApi.preview);
    api.mockReset();
    let finish!: (value: unknown) => void;
    api.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve as typeof finish; }));
    let blocked = false;
    const beforeQuery = () => { if (blocked) throw new Error("Scope changed"); };
    const viewFor = previewView(beforeQuery);
    const view = render(viewFor("old"));
    await waitFor(() => expect(api).toHaveBeenCalledWith("p", "m", "t", 0, 50, true));
    blocked = true;
    view.rerender(viewFor("new"));
    await act(async () => finish({ columns: ["value"], rows: [{ value: 17 }], has_more: false }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(screen.queryByText("17")).not.toBeInTheDocument();
    expect(api.mock.calls).toEqual([["p", "m", "t", 0, 50, true]]);
  });

  it("displays singular and formatted plural row counts in the source data preview", async () => {
    const api = vi.mocked(modelTablesApi.preview);
    api.mockReset();
    api.mockResolvedValueOnce({ columns: ["id"], rows: [{ id: 1 }], total_rows: 1, has_more: false } as never);
    const qc1 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const first = render(createElement(QueryClientProvider, { client: qc1 },
      createElement(DataPreviewPanel, { open: true, onClose: () => {}, projectId: "p", modelId: "m", tableId: "t", tableName: "Orders" })));
    expect(await screen.findByText("1 total row")).toBeInTheDocument();
    first.unmount();

    api.mockResolvedValueOnce({ columns: ["id"], rows: [{ id: 1 }], total_rows: 1234, has_more: true } as never);
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(createElement(QueryClientProvider, { client: qc2 },
      createElement(DataPreviewPanel, { open: true, onClose: () => {}, projectId: "p", modelId: "m", tableId: "t", tableName: "Orders" })));
    expect(await screen.findByText(`${(1234).toLocaleString()} total rows`)).toBeInTheDocument();
  });
});


describe("calendar dimension alias authoring", () => {
  it("preserves registered calendars while reclassifying ordinary tables", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(modelTablesApi.update).mockReset();
    vi.mocked(connectionsApi.profileTables).mockReset();
    const calendar = { id: "chosen-calendar", model_id: "m", source_id: "s", table_type: "calendar",
      alias: "business_dates", display_name: "Business dates", physical_name: "reporting.dates",
      alias_of_table_id: null, calendar_table_id: "registration" };
    const ordinary = { id: "products", model_id: "m", source_id: "s", table_type: "dim_aggregate",
      alias: "products", display_name: "Products", physical_name: "Sales.Reporting.products", alias_of_table_id: null };
    // Bug-11967: retail/Hijri hierarchy generation creates this companion
    // as dim_detail with a calendar registration, without alias_of_table_id.
    const companion = { id: "hijri-companion", model_id: "m", source_id: "s", table_type: "dim_detail",
      alias: "order_date_companion", display_name: "Order date companion", physical_name: "reporting.hijri_dates",
      alias_of_table_id: null, calendar_table_id: "hijri-registration" };
    vi.mocked(modelTablesApi.list).mockResolvedValue([calendar, companion, ordinary] as never);
    vi.mocked(modelTablesApi.profile).mockResolvedValue([
      { model_table_id: "chosen-calendar", schema: "reporting", table: "dates", classification: "dim_aggregate" },
      { model_table_id: "hijri-companion", schema: "reporting", table: "hijri_dates", classification: "fact" },
      { model_table_id: "products", schema: "Sales.Reporting", table: "products", classification: "dim_detail" },
    ] as never);
    vi.mocked(modelTablesApi.update).mockResolvedValue({ ...ordinary, table_type: "dim_detail" } as never);
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(createElement(QueryClientProvider, { client: qc }, createElement(SourceTables, {
      projectId: "p", modelId: "m", sourceId: "s", sourceType: "postgresql", connectionId: "c",
    })));
    await screen.findByText("Business dates");
    expect(screen.queryByPlaceholderText("Filter tables...")).toBeNull();
    await user.click(screen.getByRole("button", { name: /re.?classify/i }));
    await waitFor(() => expect(modelTablesApi.update).toHaveBeenCalledWith("p", "m", "s", "products", {
      table_type: "dim_detail",
    }));
    // Registered tables are profiled by id on the server, so a three-part
    // name is never split into a schema and a table on the client.
    expect(modelTablesApi.profile).toHaveBeenCalledWith("p", "m", ["products"]);
    expect(connectionsApi.profileTables).not.toHaveBeenCalled();
    expect(vi.mocked(modelTablesApi.update).mock.calls).toHaveLength(1);
    expect(await screen.findByText("Business dates")).toBeInTheDocument();
    expect(await screen.findByText("Order date companion")).toBeInTheDocument();
  });

  it("offers the existing direct-alias action for a named calendar", async () => {
    useBuilderStore.getState().reset();
    const table = { id: "chosen-calendar", model_id: "m", source_id: "s", table_type: "calendar",
      alias: "business_dates", display_name: "Business dates", physical_name: "reporting.dates",
      alias_of_table_id: null, calendar_table_id: "registration" };
    vi.mocked(modelTablesApi.list).mockResolvedValue([table] as never);
    vi.mocked(modelTablesApi.create).mockResolvedValue({ id: "delivery-calendar" } as never);
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(createElement(QueryClientProvider, { client: qc }, createElement(SourceTables, {
      projectId: "p", modelId: "m", sourceId: "s", sourceType: "postgresql", connectionId: "c",
    })));
    await screen.findByText("Business dates");
    await user.click(screen.getByRole("button", { name: /Create.*alias/i }));
    await user.type(screen.getByLabelText(/Alias/), "delivery_dates");
    await user.type(screen.getByLabelText(/Display name/), "Delivery dates");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(modelTablesApi.create).toHaveBeenCalledWith("p", "m", "s", {
      table_type: "calendar", physical_name: "reporting.dates", alias_of_table_id: "chosen-calendar",
      alias: "delivery_dates", display_name: "Delivery dates",
    }));
  });
});

async function renderSourceTables(qc: QueryClient, locale: string) {
  render(createElement(I18nContext.Provider, { value: await loadLocale(locale) },
    createElement(QueryClientProvider, { client: qc }, createElement(SourceTables, {
      projectId: "p", modelId: "m", sourceId: "s", sourceType: "postgresql", connectionId: "c",
    }))));
}

it("shows the matching and total table counts as the search changes", async () => {
  useBuilderStore.getState().reset();
  vi.mocked(modelTablesApi.list).mockResolvedValue(
    ["Orders", "Customers", "Products", "Categories"].map((name) => ({
      id: name, model_id: "m", source_id: "s", table_type: "dim_detail",
      display_name: name, physical_name: name.toLowerCase(), alias: null,
    })) as never,
  );
  await renderSourceTables(new QueryClient({ defaultOptions: { queries: { retry: false } } }), "de");
  const search = await screen.findByPlaceholderText("Tabellen filtern...");
  for (const [value, matched] of [["Orders", 1], ["ers", 2], ["absent", 0]] as const) {
    fireEvent.change(search, { target: { value } });
    expect(await screen.findByText(`Angezeigte Tabellen: ${matched} von 4`)).toBeVisible();
  }
});

it("keeps the configured BigQuery project through discovery and analyses the added table by id", async () => {
  useBuilderStore.getState().reset();
  vi.mocked(modelTablesApi.update).mockReset();
  vi.mocked(modelTablesApi.profile).mockReset();
  vi.mocked(connectionsApi.profileTables).mockReset();
  vi.mocked(modelTablesApi.list).mockResolvedValue([]);
  vi.mocked(connectionsApi.discoverTables).mockImplementation(async (_, __, schema) =>
    schema === "analytics-prod.sales" ? [
      { schema, table: "customers", type: "BASE TABLE" },
      { schema, table: "orders", type: "BASE TABLE" },
    ] : [],
  );
  vi.mocked(modelTablesApi.create).mockResolvedValue({ id: "orders-id" } as never);
  vi.mocked(tableAttributesApi.syncColumns).mockResolvedValue([] as never);
  vi.mocked(optimizerApiClient.refreshSourceStatistics).mockResolvedValue({} as never);
  vi.mocked(modelTablesApi.profile).mockResolvedValue([{
    model_table_id: "orders-id", schema: "analytics-prod.sales", table: "orders", classification: "fact",
    row_count: 5, columns: [],
  }] as never);
  vi.mocked(modelTablesApi.update).mockResolvedValue({ id: "orders-id" } as never);
  const user = userEvent.setup();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(createElement(I18nContext.Provider, { value: await loadLocale("ar") },
    createElement(QueryClientProvider, { client: qc }, createElement(SourcesPanel))));

  await user.click(await screen.findByRole("button", { name: "إضافة جداول" }));
  expect(await screen.findByText(/جدولان موجودان/)).toBeVisible();
  await user.click(await screen.findByRole("checkbox", { name: /orders/ }));
  expect(screen.getByRole("button", { name: "تصنيف تلقائي: 1 جدول" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "إضافة بدون تصنيف" }));
  expect(await screen.findByText(/تمت الإضافة بنجاح: 1 جدول/)).toBeVisible();
  await user.click(await screen.findByRole("button", { name: "نعم، تحليل" }));
  await user.click(await screen.findByRole("button", { name: "تأكيد وإضافة" }));

  await waitFor(() => expect(modelTablesApi.update).toHaveBeenCalledWith("p", "m", "s", "orders-id", {
    table_type: "fact",
  }));
  expect(modelTablesApi.create).toHaveBeenCalledWith("p", "m", "s", expect.objectContaining({
    physical_name: "analytics-prod.sales.orders",
  }));
  expect(modelTablesApi.profile).toHaveBeenCalledWith("p", "m", ["orders-id"]);
  expect(connectionsApi.profileTables).not.toHaveBeenCalled();
});

describe("Bug-11514 profiling counts beyond the safe-integer range", () => {
  it("shows the exact count string instead of the rounded number", () => {
    expect(formatProfileCount(9007199254740992, "9007199254740993"))
      .toBe(BigInt("9007199254740993").toLocaleString());
    expect(formatProfileCount(1234, null)).toBe((1234).toLocaleString());
    expect(formatProfileCount(null, null)).toBeUndefined();
  });
});

it("finds a dotted table beyond the limit, reviews its counts and refuses to register it", async () => {
  // Bug-14803, Bug-18835: the stored physical name cannot keep a dot inside a name.
  useBuilderStore.getState().reset();
  vi.mocked(modelTablesApi.list).mockResolvedValue([]);
  vi.mocked(modelTablesApi.create).mockReset().mockResolvedValue({ id: "first-id" } as never);
  vi.mocked(tableAttributesApi.syncColumns).mockResolvedValue([] as never);
  vi.mocked(optimizerApiClient.refreshSourceStatistics).mockResolvedValue({} as never);
  vi.mocked(connectionsApi.discoverTables).mockImplementation(async (_, __, schema, table) =>
    schema === "sales.west" && table === "zz_readings.2024"
      ? { tables: [{ schema, table, type: "MATERIALIZED VIEW" }], truncated: false }
      : { tables: [{ schema: "public", table: "first", type: "BASE TABLE" }], truncated: true },
  );
  const reason = "Source type does not support distinct counts.";
  vi.mocked(connectionsApi.profileTables).mockResolvedValue([{
    schema: "sales.west", table: "zz_readings.2024", classification: "dim_aggregate",
    row_count: 8, cardinality_available: false,
    columns: [
      {
        column_name: "status", data_type: "text", is_nullable: false,
        approx_distinct: 3, cardinality_ratio: 0.375,
        suggested_role: "dimension", suggested_agg: null,
      },
      {
        column_name: "payload", data_type: "json", is_nullable: true,
        approx_distinct: null, cardinality_ratio: null, cardinality_skip_reason: reason,
        suggested_role: "ignore", suggested_agg: null,
      },
    ],
  }]);
  const user = userEvent.setup();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(createElement(QueryClientProvider, { client: qc }, createElement(SourceTables, {
    projectId: "p", modelId: "m", sourceId: "s", sourceType: "postgresql", connectionId: "c",
  })));

  await user.click(screen.getByRole("button", { name: "Add Tables" }));
  expect(await screen.findByText(/More tables or datasets/)).toBeVisible();
  await user.type(screen.getByLabelText("Schema filter"), "sales.west");
  await user.type(screen.getByLabelText("Exact table name"), "zz_readings.2024");
  await user.click(screen.getByRole("button", { name: "Scan" }));
  await user.click(await screen.findByRole("checkbox", { name: /zz_readings/ }));
  await user.click(screen.getByRole("button", { name: /Auto-Classify/ }));

  expect(await screen.findByText(reason)).toBeVisible();
  expect(connectionsApi.profileTables).toHaveBeenCalledWith("p", "c", [
    { schema: "sales.west", table: "zz_readings.2024" },
  ]);
  expect(screen.getByText("3 (37.5%)")).toBeVisible();

  const refusal = /zz_readings\.2024.{0,3}a schema or table name that contains a dot cannot be added/;
  await user.click(screen.getByRole("button", { name: "Confirm and Add" }));
  expect(await screen.findByText(refusal)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(screen.getByRole("button", { name: "Add Without Classify" }));
  expect(await screen.findByText(refusal)).toBeVisible();
  expect(modelTablesApi.create).not.toHaveBeenCalled();

  await user.clear(screen.getByLabelText("Schema filter"));
  await user.clear(screen.getByLabelText("Exact table name"));
  await user.click(screen.getByRole("button", { name: "Scan" }));
  await user.click(await screen.findByRole("checkbox", { name: /first/ }));
  await user.click(screen.getByRole("button", { name: "Add Without Classify" }));
  await waitFor(() => expect(modelTablesApi.create).toHaveBeenCalledWith("p", "m", "s", expect.objectContaining({
    physical_name: "public.first",
  })));
});

it.each([
  ["a new scan replaced", { name: "Scan" }],
  ["the user cleared", undefined],
])("discards a profile that finishes after %s its selection", async (_case, scan) => {
  // Bug-18836, Bug-18876: the review must belong to the current selection.
  useBuilderStore.getState().reset();
  vi.mocked(modelTablesApi.list).mockResolvedValue([]);
  vi.mocked(connectionsApi.discoverTables).mockReset().mockResolvedValue({
    tables: [{ schema: "public", table: "orders", type: "BASE TABLE" }], truncated: false,
  });
  let finishProfile!: (value: never) => void;
  vi.mocked(connectionsApi.profileTables).mockReset().mockReturnValue(
    new Promise((resolve) => { finishProfile = resolve; }) as never,
  );
  const user = userEvent.setup();
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(createElement(QueryClientProvider, { client: qc }, createElement(SourceTables, {
    projectId: "p", modelId: "m", sourceId: "s", sourceType: "postgresql", connectionId: "c",
  })));

  await user.click(screen.getByRole("button", { name: "Add Tables" }));
  await user.click(await screen.findByRole("checkbox", { name: /orders/ }));
  await user.click(screen.getByRole("button", { name: /Auto-Classify/ }));
  await user.click(scan ? screen.getByRole("button", scan) : screen.getByRole("checkbox", { name: /orders/ }));
  await act(async () => finishProfile([{
    schema: "public", table: "orders", classification: "fact", row_count: 1, columns: [],
  }] as never));

  expect(await screen.findByRole("button", { name: /Auto-Classify/ })).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Confirm and Add" })).toBeNull();
  expect(await screen.findByRole("checkbox", { name: /orders/ })).not.toBeChecked();
});
