import { useBuilderStore } from "../../store/builderStore";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import type { Dimension, HierarchyDetail, HierarchyLevel } from "../../api/types";
import { factGroupsApi } from "../../api/client";
import HierarchyTreePreview, {
  buildHierarchyTree,
  buildHierarchyTreeQueryPlan,
  typedHierarchyValueIdentity,
} from "./HierarchyTreePreview";

const mocks = vi.hoisted(() => ({
  model: vi.fn(),
  personas: vi.fn(),
  hierarchy: vi.fn(),
  preview: vi.fn(),
  dimensions: vi.fn(),
  settings: vi.fn(),
  execute: vi.fn(),
  validate: vi.fn().mockResolvedValue({ok: true}),
}));

vi.mock("../../api/hooks", async (original) => ({
  ...(await original<typeof import("../../api/hooks")>()),
  useModel: (...args: unknown[]) => mocks.model(...args),
  usePersonas: (...args: unknown[]) => mocks.personas(...args),
}));

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn().mockResolvedValue({ id: "reader" }) },
  modelsApi: { get: vi.fn().mockImplementation(() => Promise.resolve(mocks.model().data)) },
  factGroupsApi: { list: vi.fn().mockResolvedValue([]) },
  personasApi: { list: vi.fn().mockImplementation(() => Promise.resolve(mocks.personas().data)) },
  hierarchiesApi: {
    get: (...args: unknown[]) => mocks.hierarchy(...args),
    preview: (...args: unknown[]) => mocks.preview(...args),
  },
  dimensionsApi: { list: (...args: unknown[]) => mocks.dimensions(...args) },
  modelSettingsApi: { list: (...args: unknown[]) => mocks.settings(...args) },
  fieldCompatibilityApi: {get: vi.fn().mockImplementation(async (_p, _m, scope) => ({field_surface: {
    model_id: "model-1", deployed_version_id: "deploy-1", persona_id: scope.personaId, fact_group_id: scope.factGroupId,
    dimensions: ["d-region", "d-city", "d-customer", "dim-region", "dim-city", "dim-customer", "dim-region-name", "dim-entity"],
    measures: [], hierarchies: ["hierarchy-1"], columns: [], user_defined_attributes: [],
  }}))},
  queryRouterApiClient: { execute: (...args: unknown[]) => mocks.execute(...args), validate: (...args: unknown[]) => mocks.validate(...args) },
}));

function dimension(
  id: string,
  name: string,
  sourceColumnId: string,
  tableId: string,
  displayName = name,
): Dimension {
  return {
    id,
    name,
    display_name: displayName,
    description: null,
    display_folder: null,
    source_column_id: sourceColumnId,
    source_column_name: `${name}_physical`,
    source_table_id: tableId,
    source_table_alias: tableId,
    source_table_display_name: tableId,
    user_defined_attribute_id: null,
    user_defined_attribute_name: null,
    is_time_dim: false,
    time_grain: null,
    redundant_partner: null,
  };
}

function attribute(id: string, name: string, tableId: string) {
  return {
    id,
    name,
    table_id: tableId,
    table_name: tableId,
    data_type: "string",
    source: "physical_column" as const,
  };
}

const REGION = dimension("dim-region", "region_alias", "col-region", "table-region", "Region");
const REGION_NAME = dimension("dim-region-name", "region_caption", "col-region-name", "table-region", "Region name");
const CITY = dimension("dim-city", "city-name", "col-city", "table-city", "City");
const EXTRA_LEAF = dimension("dim-entity", "entity_id", "col-entity", "table-city", "Entity");
const DIMENSIONS = [REGION, REGION_NAME, CITY, EXTRA_LEAF];

function hierarchy(overrides: Partial<HierarchyDetail> = {}): HierarchyDetail {
  const levels: HierarchyLevel[] = [
    {
      id: "level-region",
      name: "Region",
      ordinal: 0,
      key_attribute: attribute("col-region", "region_column", "table-region"),
      attributes: [{
        id: "level-region-caption",
        attribute: attribute("col-region-name", "region_name_column", "table-region"),
        role: "display",
      }],
      description: "Sales region",
      time_unit: null,
      allowed_time_calcs: [],
    },
    {
      id: "level-city",
      name: "City",
      ordinal: 1,
      key_attribute: attribute("col-city", "city_column", "table-city"),
      attributes: [],
      description: null,
      time_unit: null,
      allowed_time_calcs: [],
    },
  ];
  return {
    id: "hierarchy-1",
    model_id: "model-1",
    name: "Geography",
    type: "explicit",
    dimension_kind: "geo",
    description: null,
    calendar_type: null,
    fiscal_year_start_month: null,
    levels,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function renderPreview() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    queryClient,
    ...render(
    <QueryClientProvider client={queryClient}>
      <I18nContext.Provider value={en}>
        <HierarchyTreePreview projectId="project-1" modelId="model-1" hierarchyId="hierarchy-1" />
      </I18nContext.Provider>
    </QueryClientProvider>,
    ),
  };
}

const normalRows = [
  {
    level_0_key: "EMEA",
    level_0_display_0: "Europe",
    leaf_node: "London",
    sample_count: 2,
  },
];

describe("hierarchy tree preview query and tree model", () => {
  it("quotes canonical published dimension names and groups the complete bounded projection", () => {
    const quotedHierarchy = hierarchy({
      levels: [
        {
          ...hierarchy().levels[0],
          key_attribute: attribute("col-region", "ignored physical name", "table-region"),
          attributes: [{
            id: "caption",
            attribute: attribute("col-region-name", "ignored caption name", "table-region"),
            role: "display",
          }],
        },
        {
          ...hierarchy().levels[1],
          key_attribute: attribute("col-city", "ignored city name", "table-city"),
        },
      ],
    });
    const escapedDimensions = [
      { ...REGION, name: 'region"alias' },
      { ...REGION_NAME, name: 'region"caption' },
      { ...CITY, name: "city alias" },
      EXTRA_LEAF,
    ];
    const plan = buildHierarchyTreeQueryPlan(quotedHierarchy, escapedDimensions, 'model"y', 37);

    expect(plan.sql).toBe(
      'SELECT "level_0_key", "level_0_display_0", "leaf_node", COUNT(1) AS "sample_count" ' +
        'FROM (SELECT "region""alias" AS "level_0_key", "region""caption" AS "level_0_display_0", "city alias" AS "leaf_node" FROM "model""y" LIMIT 37) AS "hierarchy_sample" ' +
        'GROUP BY "level_0_key", "level_0_display_0", "leaf_node"',
    );
    expect(plan.sql).not.toMatch(/ORDER\s+BY/i);
    expect(plan.sql).not.toContain("ignored physical name");
    expect(plan.fields).toHaveLength(3);
    expect(plan.leafIsTerminalKey).toBe(true);
  });

  it("accepts a one-row sample and rejects a non-positive sample size", () => {
    expect(buildHierarchyTreeQueryPlan(hierarchy(), DIMENSIONS, "modely", 1).sql)
      .toContain("LIMIT 1");
    expect(buildHierarchyTreeQueryPlan(hierarchy(), DIMENSIONS, "modely", 1001).sql)
      .toContain("LIMIT 1001");
    expect(() => buildHierarchyTreeQueryPlan(hierarchy(), DIMENSIONS, "modely", 0))
      .toThrowError("invalid_sample_size");
  });

  it("keeps typed keys and full ancestor paths distinct, and reports caption variations without choosing one", () => {
    const base = hierarchy();
    const plan = buildHierarchyTreeQueryPlan(base, DIMENSIONS, "modely", 100);
    const rows = [
      { level_0_key: "GB", level_0_display_0: "United Kingdom", leaf_node: "London", sample_count: 2 },
      { level_0_key: "GB", level_0_display_0: "Great Britain", leaf_node: "London", sample_count: 3 },
      { level_0_key: "US", level_0_display_0: "United States", leaf_node: "London", sample_count: 1 },
      { level_0_key: null, level_0_display_0: "Unknown", leaf_node: "", sample_count: 1 },
      { level_0_key: "None", level_0_display_0: "Literal None", leaf_node: "", sample_count: 1 },
    ];
    const tree = buildHierarchyTree(base, plan, rows);

    expect(tree.roots).toHaveLength(4);
    expect(tree.captionConflictCount).toBe(1);
    expect(tree.roots.map((node) => node.keyValue)).toEqual([null, "GB", "None", "US"]);
    const gb = tree.roots.find((node) => node.keyValue === "GB")!;
    const us = tree.roots.find((node) => node.keyValue === "US")!;
    expect(gb.displayValues[0].values).toEqual(["United Kingdom", "Great Britain"]);
    expect(gb.children[0].sampleRows).toBe(5);
    expect(us.children[0].sampleRows).toBe(1);
    expect(typedHierarchyValueIdentity(null)).not.toBe(typedHierarchyValueIdentity("None"));
    expect(typedHierarchyValueIdentity("")).not.toBe(typedHierarchyValueIdentity(0));
    expect(typedHierarchyValueIdentity(0)).not.toBe(typedHierarchyValueIdentity("0"));
  });

  it("uses admitted keys when optional captions are unpublished or blank", () => {
    // Bug-13037: an optional label must not prevent review of published keys.
    const base = hierarchy();
    const plan = buildHierarchyTreeQueryPlan(base, DIMENSIONS.filter((d) => d.id !== REGION_NAME.id), "modely", 100);
    expect(plan.levels[0].displayFields).toEqual([]);
    expect(plan.sql).not.toContain('"region_caption"');
    const withCaptions = buildHierarchyTreeQueryPlan(base, DIMENSIONS, "modely", 100);
    const tree = buildHierarchyTree(base, withCaptions, [
      { level_0_key: "GB", level_0_display_0: null, leaf_node: "London", sample_count: 2 },
      { level_0_key: "GB", level_0_display_0: "GB", leaf_node: "London", sample_count: 3 },
    ]);
    expect(tree.captionConflictCount).toBe(0);
    expect(tree.roots[0].children[0].sampleRows).toBe(5);
  });

  it("orders numeric members naturally inside each typed ancestor path", () => {
    const base = hierarchy();
    const plan = buildHierarchyTreeQueryPlan(base, DIMENSIONS, "modely", 100);
    const tree = buildHierarchyTree(base, plan, [10, 2, 1].map((month) => ({
      level_0_key: 2026, level_0_display_0: "2026", leaf_node: month, sample_count: 1,
    })));
    expect(tree.roots[0].children.map((node) => node.keyValue)).toEqual([1, 2, 10]);
  });

  it("adds a selected leaf as a local child when a segment's declared source leaf is unavailable", () => {
    const segmented = hierarchy({
      type: "segment",
      segment_config: {
        source_attribute_id: "private-source-code",
        source_attribute_source: "physical_column",
      },
    });
    const plan = buildHierarchyTreeQueryPlan(segmented, DIMENSIONS, "modely", 25, EXTRA_LEAF.id);
    expect(plan.leafIsTerminalKey).toBe(false);
    expect(plan.sql).toContain('"entity_id" AS "leaf_node"');
    expect(plan.sql).toContain('GROUP BY "level_0_key", "level_0_display_0", "level_1_key", "leaf_node"');
  });

  it.each([
    ["explicit", null, null],
    ["date_embedded", "standard", null], ["date_embedded", "fiscal", null],
    ["date_embedded", "iso_week", null], ["date_embedded", "retail_445", null],
    ["date_embedded", "hijri", null], ["date_embedded", "thai_buddhist", null],
    ["segment", null, "delimiter"], ["segment", null, "positional"],
  ] as const)("retains the published field contract for %s / %s / %s", (type, calendar, mode) => {
    // Bug-10801 / Bug-13037: UI contract matrix, not proof of live calendar arithmetic.
    const base = hierarchy({ type, calendar_type: calendar,
      fiscal_year_start_month: calendar === "fiscal" ? 4 : null,
      ...(type === "date_embedded" ? { date_config: {
        source_attribute_id: "col-entity", source_attribute_source: "physical_column",
      } } : {}),
      ...(type === "segment" ? { segment_config: {
        mode, delimiter: "-", source_attribute_id: "col-entity", source_attribute_source: "physical_column",
      } } : {}),
    });
    // The first key is a calculated attribute, the next is on a different table.
    base.levels[0] = { ...base.levels[0], key_attribute: {
      ...base.levels[0].key_attribute, id: "calculated-key", source: "user_defined_attribute",
    } };
    const published = [{ ...REGION, source_column_id: null, user_defined_attribute_id: "calculated-key" }, ...DIMENSIONS.slice(1)];
    const plan = buildHierarchyTreeQueryPlan(base, published, "modely", 100);
    expect(plan.sql).toContain('FROM "modely" LIMIT 100');
    expect(plan.sql).not.toContain("region_column");
    expect(plan.sql).not.toMatch(/EXTRACT|SPLIT_PART|SUBSTRING|ORDER BY/i);
    const row = Object.fromEntries(plan.fields.map((field) => [field.alias, `member:${field.alias}`]));
    const tree = buildHierarchyTree(base, plan, [{ ...row, sample_count: 3 }]);
    let leaf = tree.roots[0];
    while (leaf.children.length) leaf = leaf.children[0];
    expect(leaf.sampleRows).toBe(3);
    expect(tree.captionConflictCount).toBe(0);
  });

  it("shows an empty tree when the bounded query returns no groups", () => {
    const base = hierarchy();
    const plan = buildHierarchyTreeQueryPlan(base, DIMENSIONS, "modely", 100);
    expect(buildHierarchyTree(base, plan, [])).toMatchObject({ roots: [], returnedRows: 0 });
  });
});

describe("HierarchyTreePreview", () => {
  beforeEach(() => {
  useBuilderStore.getState().reset();
    vi.clearAllMocks();
    mocks.model.mockReturnValue({
      data: { slug: "modely", deployed_version_id: "deploy-1" },
      isLoading: false,
      isFetching: false,
      error: null,
    });
    mocks.personas.mockReturnValue({
      data: [{ id: "persona-viewer", name: "Regional viewer" }],
      isLoading: false,
    });
    mocks.hierarchy.mockResolvedValue(hierarchy());
    mocks.dimensions.mockResolvedValue(DIMENSIONS);
    mocks.settings.mockResolvedValue({ items: [] });
    mocks.execute.mockResolvedValue({
      rows: normalRows,
      columns: [],
      route_type: "source",
      aggregate_id: null,
      executed_deployed_version_id: "deploy-1",
    });
  });

  it("uses the selected persona, deployed owner metadata, and the normal bounded query path", async () => {
    const user = userEvent.setup();
    renderPreview();
    await screen.findByRole("button", { name: "Run tree preview" });

    await user.click(screen.getByRole("combobox", { name: "Persona" }));
    await user.click(await screen.findByRole("option", { name: "Regional viewer" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    const [request, personaId, signal] = mocks.execute.mock.calls[0];
    expect(request).toMatchObject({ model_id: "model-1", protocol: "jdbc" });
    expect(request.raw_query).toContain(
      'SELECT "level_0_key", "level_0_display_0", "leaf_node", COUNT(1) AS "sample_count"',
    );
    expect(request.raw_query).toContain('FROM "modely" LIMIT 100) AS "hierarchy_sample"');
    expect(request.raw_query).toContain('GROUP BY "level_0_key", "level_0_display_0", "leaf_node"');
    expect(request.raw_query).not.toMatch(/ORDER\s+BY/i);
    expect(personaId).toBe("persona-viewer");
    expect(signal).toBeInstanceOf(AbortSignal);
    expect(mocks.hierarchy).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      "hierarchy-1",
      expect.objectContaining({ personaId: "persona-viewer", deployedOnly: true }),
    );
    expect(mocks.dimensions).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      expect.any(AbortSignal),
      { personaId: "persona-viewer", deployedOnly: true, deployedVersionId: "deploy-1", factGroupId: null, principalKey: expect.any(String) },
    );
    expect(await screen.findByRole("tree", { name: "Hierarchy tree for Geography" })).toBeInTheDocument();
    expect(screen.getByText("2 sample rows")).toBeInTheDocument();
  });

  it("requires a visible leaf choice when a segment source attribute is not published", async () => {
    const segmented = hierarchy({
      type: "segment",
      segment_config: {
        source_attribute_id: "hidden-source-code",
        source_attribute_source: "physical_column",
      },
    });
    mocks.hierarchy.mockResolvedValue(segmented);
    const user = userEvent.setup();
    renderPreview();

    const leafPicker = await screen.findByRole("combobox", { name: "Leaf attribute" });
    expect(screen.getByText(/Choose a published dimension/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run tree preview" })).toBeDisabled();
    await user.click(leafPicker);
    await user.click(await screen.findByRole("option", { name: "Entity" }));
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    expect(mocks.execute.mock.calls[0][0].raw_query).toContain('"entity_id" AS "leaf_node"');
  });

  it("shows both grouped paths without a warning when the sample fits the row cap exactly", async () => {
    const rowCap = 2;
    mocks.settings.mockResolvedValueOnce({ items: [{ key: "result.max_rows", effective_value: rowCap }] });
    mocks.execute.mockResolvedValueOnce({
      rows: [
        { ...normalRows[0], sample_count: 1 },
        { ...normalRows[0], leaf_node: "Paris", sample_count: 1 },
      ],
      executed_deployed_version_id: "deploy-1",
      truncated: false,
    });
    const user = userEvent.setup();
    renderPreview();
    const sampleInput = screen.getByRole("spinbutton", { name: "Sample rows" });
    await user.clear(sampleInput);
    await user.type(sampleInput, String(rowCap));
    const run = screen.getByRole("button", { name: "Run tree preview" });
    await waitFor(() => expect(run).toBeEnabled());
    await user.click(run);

    expect(await screen.findByRole("treeitem", { name: "City: London" })).toBeVisible();
    expect(screen.getByRole("treeitem", { name: "City: Paris" })).toBeVisible();
    expect(screen.queryByText(/The query router truncated this preview/)).toBeNull();
    const [request] = mocks.execute.mock.calls[0];
    expect(request.row_limit ?? rowCap).toBeGreaterThanOrEqual(rowCap);
  });

  it.each([
    { limit: 1, message: "The query router truncated this preview at the row limit of 1." },
    { limit: null, message: "The query router truncated this preview." },
  ])("shows partial hierarchy paths when the router reports truncation (limit $limit)", async ({ limit, message }) => {
    mocks.settings.mockResolvedValueOnce({ items: [{ key: "result.max_rows", effective_value: 2 }] });
    mocks.execute.mockResolvedValueOnce({
      rows: normalRows, executed_deployed_version_id: "deploy-1", truncated: true, row_limit: limit,
    });
    const user = userEvent.setup();
    renderPreview();
    const run = screen.getByRole("button", { name: "Run tree preview" });
    await waitFor(() => expect(run).toBeEnabled());
    await user.click(run);

    expect(await screen.findByText(message, { exact: false })).toBeVisible();
    expect(mocks.execute.mock.calls[0][0]).toMatchObject({ row_limit: 1 });
    expect(screen.getByRole("treeitem", { name: "City: London" })).toBeVisible();

    await user.click(run);
    expect(await screen.findByRole("treeitem", { name: "City: London" })).toBeVisible();
    expect(screen.queryByText(message, { exact: false })).toBeNull();
  });

  it("surfaces a query-router refusal and does not try another execution path", async () => {
    mocks.execute.mockRejectedValueOnce({
      response: { status: 403, data: { detail: "The selected persona cannot bind this hierarchy." } },
    });
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await userEvent.click(await screen.findByRole("button", { name: "Run tree preview" }));

    expect(await screen.findByText(en["hierarchyTree.errors.access_denied"])).toBeVisible();
    expect(screen.getByText("The selected persona cannot bind this hierarchy.")).not.toBeVisible();
    expect(mocks.execute).toHaveBeenCalledTimes(1);
    expect(mocks.hierarchy).toHaveBeenCalledTimes(1);
  });

  it("provides readable errors and keeps technical diagnostics optional", async () => {
    // Bug-13037: catch-path error codes must never be the default user message.
    mocks.execute.mockResolvedValueOnce({ rows: [{ level_0_key: "GB", level_0_display_0: "Britain", sample_count: 2 }],
      columns: [], executed_deployed_version_id: "deploy-1" });
    const user = userEvent.setup();
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));
    expect(await screen.findByText(en["hierarchyTree.errors.result_column_missing"])).toBeVisible();
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    const code = screen.getByText("result_column_missing", { exact: true });
    expect(code).not.toBeVisible();
    await user.click(screen.getByText("Technical details", { exact: true }));
    expect(code).toBeVisible();
    expect(mocks.execute).toHaveBeenCalledTimes(1);
  });

  it("supports search, branch controls, details and keyboard review without querying again", async () => {
    const user = userEvent.setup();
    mocks.execute.mockResolvedValueOnce({ rows: [...normalRows,
      { level_0_key: "EMEA", level_0_display_0: "Europe", leaf_node: "Paris", sample_count: 3 }],
      columns: [], executed_deployed_version_id: "deploy-1" });
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Run tree preview" }));
    const root = await screen.findByRole("treeitem", { name: "Region: Europe" });
    expect(root).toHaveAttribute("aria-owns");
    expect(screen.queryByText("Key: EMEA")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Collapse all" }));
    expect(root).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("treeitem", { name: "City: London" })).toBeNull();
    act(() => root.focus());
    await user.keyboard("{ArrowRight}{ArrowRight}");
    expect(screen.getByRole("treeitem", { name: "City: London" })).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(root).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Expand all" }));
    expect(screen.getByRole("treeitem", { name: "City: Paris" })).toBeVisible();
    await user.type(screen.getByRole("searchbox", { name: "Find a member" }), "Paris");
    expect(screen.getByRole("treeitem", { name: "Region: Europe" })).toBeVisible();
    expect(screen.queryByRole("treeitem", { name: "City: London" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show details" }));
    expect(screen.getByText("Key: EMEA")).toBeVisible();
    expect(mocks.execute).toHaveBeenCalledTimes(1);
  });

  it("shows the owner's deny-all receipt as a permission restriction rather than an empty sample", async () => {
    mocks.execute.mockResolvedValueOnce({
      rows: [], columns: [], route_type: "source", aggregate_id: null,
      security_rules_applied: ["__deny_all__"],
      executed_deployed_version_id: "deploy-1",
    });
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Run tree preview" }));

    expect(await screen.findByText(en["query.rowSecurityDeniedBody"])).toBeInTheDocument();
    expect(screen.queryByRole("tree")).toBeNull();
    expect(mocks.execute).toHaveBeenCalledTimes(1);
  });

  it.each(["key withheld", "dimension unpublished"])("shows the published member paths with %s", async (reason) => {
    const user = userEvent.setup();
    mocks.dimensions.mockResolvedValue(DIMENSIONS.filter((dimension) => dimension.id !== REGION.id));
    if (reason === "key withheld") {
      const detail = hierarchy();
      detail.levels[0] = { ...detail.levels[0], key_attribute: null };
      mocks.hierarchy.mockResolvedValue(detail);
    }
    mocks.preview.mockResolvedValueOnce({
      sample_size: 100, warnings: [], members: [
        { value_path: ["North", 4], key_value: "4", caption: "Northern capital" },
        { value_path: ["South", 4], key_value: "4", caption: "Southern capital" },
      ],
    });
    renderPreview();
    await user.click(await screen.findByRole("combobox", { name: "Persona" }));
    await user.click(await screen.findByRole("option", { name: "Regional viewer" }));
    const run = screen.getByRole("button", { name: "Run tree preview" });
    await waitFor(() => expect(run).toBeEnabled());
    await user.click(run);

    expect(await screen.findByText("Northern capital")).toBeVisible();
    expect(screen.getByText("Southern capital")).toBeVisible();
    await user.click(screen.getByRole("treeitem", { name: "Region: North" }));
    expect(screen.queryByText("Northern capital")).toBeNull();
    expect(screen.getByText("Southern capital")).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Leaf attribute" })).toBeNull();
    expect(mocks.preview).toHaveBeenCalledWith("project-1", "model-1", "hierarchy-1", {
      sample_size: 100, expand_level: 1, include_key_path: true, include_level_counts: false,
    }, expect.objectContaining({ personaId: "persona-viewer", deployedVersionId: "deploy-1" }), expect.any(AbortSignal));
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("reports an ambiguous published attribute without crashing the hierarchy drawer", async () => {
    mocks.dimensions.mockResolvedValue([
      ...DIMENSIONS,
      { ...REGION, id: "dim-region-alias", name: "second_region_alias" },
    ]);
    renderPreview();

    expect(await screen.findByText(en["hierarchyTree.errors.ambiguous_attribute"])).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run tree preview" })).toBeDisabled();
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("does not display query rows from a different deployed version than the preview metadata", async () => {
    const { queryClient } = renderPreview();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    mocks.execute.mockResolvedValueOnce({
      rows: normalRows, columns: [], route_type: "source", aggregate_id: null,
      executed_deployed_version_id: "deploy-2",
    });
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Run tree preview" }));

    await waitFor(() => expect(mocks.execute).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(en["hierarchyTree.executionVersionRetry"])).toBeInTheDocument();
    expect(screen.queryByRole("tree")).toBeNull();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["models", "project-1", "model-1"] });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["hierarchy-tree-definition", "project-1", "model-1", "hierarchy-1", null, "deploy-1", { personaId: null, factGroupId: null, deployedVersionId: "deploy-1", principalKey: expect.any(String) }],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["hierarchy-tree-dimensions", "project-1", "model-1", null, "deploy-1", { personaId: null, factGroupId: null, deployedVersionId: "deploy-1", principalKey: expect.any(String) }],
    });
    await waitFor(() => expect(mocks.hierarchy).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(mocks.dimensions).toHaveBeenCalledTimes(2));
  });

  it("withholds results when the execute receipt omits its deployed version", async () => {
    mocks.execute.mockResolvedValueOnce({ rows: normalRows, columns: [], route_type: "source", aggregate_id: null });
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Run tree preview" }));

    expect(await screen.findByText(en["hierarchyTree.executionVersionRetry"])).toBeInTheDocument();
    expect(screen.queryByRole("tree")).toBeNull();
  });

  it("keeps genuine empty and row-security narrowed samples distinct from deny-all", async () => {
    mocks.execute.mockResolvedValueOnce({
      rows: [], columns: [], route_type: "source", aggregate_id: null,
      executed_deployed_version_id: "deploy-1",
    });
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name: "Run tree preview" }));
    expect(await screen.findByText(en["hierarchyTree.empty"])).toBeInTheDocument();
    expect(screen.queryByText(en["query.rowSecurityDeniedBody"])).toBeNull();

    mocks.execute.mockResolvedValueOnce({
      rows: normalRows, columns: [], route_type: "source", aggregate_id: null,
      security_rules_applied: ["region-rule"],
      executed_deployed_version_id: "deploy-1",
    });
    const runButton = screen.getByRole("button", { name: "Run tree preview" });
    await userEvent.click(runButton);
    expect(await screen.findByRole("tree", { name: "Hierarchy tree for Geography" })).toBeInTheDocument();
    expect(screen.queryByText(en["query.rowSecurityDeniedBody"])).toBeNull();
  });

  it("aborts an in-flight request and hides its result when sample settings change", async () => {
    let capturedSignal: AbortSignal | null = null;
    mocks.execute.mockImplementation((_request: unknown, _persona: unknown, signal: AbortSignal) => {
      capturedSignal = signal;
      return new Promise(() => {});
    });
    const user = userEvent.setup();
    renderPreview();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run tree preview" })).toBeEnabled());
    await user.click(await screen.findByRole("button", { name: "Run tree preview" }));
    await waitFor(() => expect(capturedSignal).toBeInstanceOf(AbortSignal));

    const sampleInput = screen.getByRole("spinbutton", { name: "Sample rows" });
    await user.clear(sampleInput);
    await user.type(sampleInput, "200");
    await waitFor(() => expect(capturedSignal?.aborted).toBe(true));
    expect(screen.queryByRole("tree")).toBeNull();
  });
});
describe("hierarchy selected group transport", () => {
  it("uses the same current group for metadata and preview execution", async () => {
    useBuilderStore.getState().reset();
    mocks.model.mockReturnValue({data: {slug: "modely", deployed_version_id: "deploy-1"}});
    mocks.personas.mockReturnValue({data: []});
    mocks.hierarchy.mockResolvedValue(hierarchy());
    mocks.dimensions.mockResolvedValue(DIMENSIONS);
    mocks.execute.mockReset().mockResolvedValue({rows: normalRows, columns: [], executed_deployed_version_id: "deploy-1"});
    vi.mocked(factGroupsApi.list).mockResolvedValue([{id: "sales", name: "Sales"}, {id: "cost", name: "Cost"}] as never);
    renderPreview();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", {factGroupId: "sales"}));
    await waitFor(() => expect(mocks.hierarchy).toHaveBeenLastCalledWith("project-1", "model-1", "hierarchy-1", expect.objectContaining({factGroupId: "sales", deployedVersionId: "deploy-1", principalKey: expect.any(String)})));
    await waitFor(() => expect(screen.getByRole("button", {name: "Run tree preview"})).toBeEnabled());
    await userEvent.click(screen.getByRole("button", {name: "Run tree preview"}));
    await waitFor(() => expect(mocks.execute).toHaveBeenCalledWith(expect.objectContaining({fact_group_id: "sales"}), null, expect.any(AbortSignal)));
  });
});

describe("hierarchy scoped query barrier", () => {
  it("does not execute after refusal or a stale positive validation", async () => {
    useBuilderStore.getState().reset();
    mocks.model.mockReturnValue({data: {slug: "modely", deployed_version_id: "deploy-1"}});
    mocks.personas.mockReturnValue({data: []});
    mocks.hierarchy.mockResolvedValue(hierarchy());
    mocks.dimensions.mockResolvedValue(DIMENSIONS);
    mocks.execute.mockReset();
    vi.mocked(factGroupsApi.list).mockResolvedValue([{id: "sales"}, {id: "cost"}] as never);
    renderPreview();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", {factGroupId: "sales"}));
    const run = await screen.findByRole("button", {name: "Run tree preview"});
    await waitFor(() => expect(run).toBeEnabled());
    mocks.validate.mockResolvedValueOnce({ok: false, errors: ["Outside selected group"]});
    await userEvent.click(run);
    expect(await screen.findByText("Outside selected group")).toBeInTheDocument();
    expect(mocks.execute).not.toHaveBeenCalled();
    let resolve!: (result: unknown) => void;
    mocks.validate.mockImplementationOnce(() => new Promise(done => {resolve = done;}));
    await userEvent.click(run);
    await waitFor(() => expect(resolve).toBeTypeOf("function"));
    expect(mocks.validate).toHaveBeenLastCalledWith(expect.objectContaining({fact_group_id: "sales"}), null);
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", {factGroupId: "cost"}));
    await act(async () => resolve({ok: true}));
    expect(mocks.execute).not.toHaveBeenCalled();
  });

  it("renders a singular sample-row count when a hierarchy node contains one sampled row", async () => {
    useBuilderStore.getState().reset();
    mocks.model.mockReturnValue({ data: { slug: "modely", deployed_version_id: "deploy-1" }, isLoading: false, isFetching: false, error: null });
    mocks.personas.mockReturnValue({ data: [], isLoading: false });
    mocks.hierarchy.mockResolvedValue(hierarchy());
    mocks.dimensions.mockResolvedValue(DIMENSIONS);
    mocks.settings.mockResolvedValue({ items: [] });
    mocks.execute.mockReset().mockResolvedValue({
      rows: [{ ...normalRows[0], sample_count: 1 }],
      columns: [],
      executed_deployed_version_id: "deploy-1",
    });
    vi.mocked(factGroupsApi.list).mockResolvedValue([] as never);
    renderPreview();
    const run = await screen.findByRole("button", { name: "Run tree preview" });
    await waitFor(() => expect(run).toBeEnabled());
    await userEvent.click(run);
    expect((await screen.findAllByText("1 sample row")).length).toBeGreaterThan(0);
    expect(screen.queryByText("1 sample rows")).toBeNull();
  });
});
