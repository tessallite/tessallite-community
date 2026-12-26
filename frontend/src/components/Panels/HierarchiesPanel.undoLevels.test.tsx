import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import HierarchiesPanel, { hierarchyLevelToCreate } from "./HierarchiesPanel";
import type { HierarchyLevel } from "../../api/types";
import { hierarchiesApi } from "../../api/client";

// Bug-8314: deleting a hierarchy must record enough undo data to restore the
// drill levels, not only the header. Producer half of the contract: the panel
// snapshots levels into the record's __levels key using hierarchyLevelToCreate;
// consumer half (replay via hierarchiesApi.createLevel) is covered in
// useCanvasHistory.test.tsx. The two halves meet on the HierarchyLevelCreate
// field names asserted here.

const calendarChoices = vi.hoisted(() => ({ enabled: false }));
const batchCreateDateMock = vi.hoisted(() => vi.fn());
const dateColumnsMock = vi.hoisted(() => vi.fn());

const authState = vi.hoisted(() => ({ canEdit: true }));
const health = vi.hoisted(() => vi.fn());
const recordDeleteMock = vi.hoisted(() => vi.fn());
const listLevelsMock = vi.hoisted(() => vi.fn());
const getHierarchyMock = vi.hoisted(() => vi.fn());
const deleteHierarchyMock = vi.hoisted(() => vi.fn());

vi.mock("../../auth/useCanAuthorModel", () => ({
  useCanAuthorModel: () => authState.canEdit,
}));

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useHierarchies: () => ({
    data: [
      {
        id: "hierarchy-1",
        name: "Geography",
        type: "explicit",
        level_names: ["Country", "City"],
      },
    ],
    isLoading: false,
  }),
  useHierarchy: () => ({ data: null, isLoading: false }),
  useSources: () => ({ data: [], isLoading: false }),
  useAllModelTables: () => ({ data: calendarChoices.enabled ? [{ id: "chosen-calendar", source_id: "business-source",
    table_type: "calendar", display_name: "Business dates", alias: "business_dates",
    physical_name: "dates", calendar_table_id: "registration" }] : [], isLoading: false }),
  useMeasures: () => ({ data: [], isLoading: false }),
  useTableAttributes: () => ({
    data: calendarChoices.enabled ? [{ id: "business-date", name: "business_day", data_type: "date" }] : [],
    isLoading: false,
  }),
  useDimensions: () => ({ data: [], isLoading: false }),
}));

vi.mock("../../api/client", () => ({
  calendarApi: {
    types: async () => [{ calendar_type: "iso_week", available: true, supports_expressions: true }],
  },
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  hierarchiesApi: {
    health,
    listLevels: (...args: unknown[]) => listLevelsMock(...args),
    get: (...args: unknown[]) => getHierarchyMock(...args),
    create: vi.fn(),
    update: vi.fn(),
    delete: (...args: unknown[]) => deleteHierarchyMock(...args),
    createLevel: vi.fn(),
    updateLevel: vi.fn(),
    deleteLevel: vi.fn(),
    reorderLevels: vi.fn(),
    generateDate: vi.fn(),
    generateSegment: vi.fn(),
    listUnassignedDates: (...args: unknown[]) => dateColumnsMock(...args),
    batchCreateDate: (...args: unknown[]) => batchCreateDateMock(...args),
    createDateIntelligence: vi.fn(),
    preview: vi.fn(),
  },
}));

vi.mock("../Builder/emitDrawerHistory", () => ({
  recordCreate: vi.fn(),
  recordUpdate: vi.fn(),
  recordDelete: recordDeleteMock,
}));

vi.mock("../Confirm", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

const LEVELS: HierarchyLevel[] = [
  {
    id: "level-1",
    name: "Country",
    ordinal: 0,
    key_attribute: {
      id: "attr-1",
      name: "country_key",
      table_id: "t1",
      table_name: "T1",
      data_type: "string",
      source: "physical_column",
    },
    attributes: [
      {
        id: "la-1",
        attribute: {
          id: "attr-2",
          name: "country_name",
          table_id: "t1",
          table_name: "T1",
          data_type: "string",
          source: "physical_column",
        },
        role: "display",
      },
    ],
    description: "Country level",
    time_unit: null,
    allowed_time_calcs: [],
  },
  {
    id: "level-2",
    name: "City",
    ordinal: 1,
    key_attribute: {
      id: "attr-3",
      name: "city_key",
      table_id: "t1",
      table_name: "T1",
      data_type: "string",
      source: "physical_column",
    },
    attributes: [],
    description: null,
    time_unit: null,
    allowed_time_calcs: [],
  },
];

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={queryClient}>
        <I18nContext.Provider value={en}>
          <Routes>
            <Route path="/projects/:projectId/models/:modelId" element={<HierarchiesPanel />} />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return queryClient;
}

describe("HierarchiesPanel delete-undo level snapshot (Bug-8314)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    authState.canEdit = true;
    calendarChoices.enabled = false;
    dateColumnsMock.mockResolvedValue([]);
    batchCreateDateMock.mockResolvedValue({ created_hierarchies: 1, created_aliases: 0, skipped: [] });
    health.mockResolvedValue([]);
    listLevelsMock.mockResolvedValue(LEVELS);
    getHierarchyMock.mockResolvedValue({ id: "hierarchy-1", date_config: null });
    deleteHierarchyMock.mockResolvedValue(undefined);
  });

  it("maps a server level row to the HierarchyLevelCreate payload the replayer consumes", () => {
    expect(hierarchyLevelToCreate(LEVELS[0])).toEqual({
      name: "Country",
      ordinal: 0,
      key_attribute_id: "attr-1",
      key_attribute_source: "physical_column",
      description: "Country level",
      time_unit: null,
      allowed_time_calcs: [],
      key_encoding: null,
      attributes: [
        { attribute_id: "attr-2", attribute_source: "physical_column", role: "display" },
      ],
    });
    expect(hierarchyLevelToCreate(LEVELS[1])).toEqual({
      name: "City",
      ordinal: 1,
      key_attribute_id: "attr-3",
      key_attribute_source: "physical_column",
      description: undefined,
      time_unit: null,
      allowed_time_calcs: [],
      key_encoding: null,
      attributes: [],
    });
  });

  it("records the level snapshot in the delete-undo record alongside the header", async () => {
    renderPanel();

    // The health probe resolves empty; wait for the list row to be present.
    await screen.findByText("Geography");
    await userEvent.click(screen.getByTestId("hierarchy-delete-hierarchy-1"));

    await waitFor(() => expect(deleteHierarchyMock).toHaveBeenCalledTimes(1));
    // The snapshot is fetched BEFORE the delete, so the undo record carries it.
    expect(listLevelsMock).toHaveBeenCalledWith("project-1", "model-1", "hierarchy-1");
    expect(deleteHierarchyMock).toHaveBeenCalledWith("project-1", "model-1", "hierarchy-1");
    expect(recordDeleteMock).toHaveBeenCalledTimes(1);
    const [, entity, id, data] = recordDeleteMock.mock.calls[0] as [unknown, string, string, Record<string, unknown>];
    expect(entity).toBe("hierarchy");
    expect(id).toBe("hierarchy-1");
    expect(data).toMatchObject({
      name: "Geography",
      type: "explicit",
    });
    expect(data.__levels).toEqual([
      {
        name: "Country",
        ordinal: 0,
        key_attribute_id: "attr-1",
        key_attribute_source: "physical_column",
        description: "Country level",
        time_unit: null,
        allowed_time_calcs: [],
        key_encoding: null,
        attributes: [
          { attribute_id: "attr-2", attribute_source: "physical_column", role: "display" },
        ],
      },
      {
        name: "City",
        ordinal: 1,
        key_attribute_id: "attr-3",
        key_attribute_source: "physical_column",
        description: undefined,
        time_unit: null,
        allowed_time_calcs: [],
        key_encoding: null,
        attributes: [],
      },
    ]);
  });

  it("records the period date so Undo can restore a period hierarchy (Bug-10884)", async () => {
    const dateConfig = { source_attribute_id: "c-date", source_attribute_source: "physical_column" };
    getHierarchyMock.mockResolvedValue({ id: "hierarchy-1", date_config: dateConfig });
    renderPanel();
    await screen.findByText("Geography");
    await userEvent.click(screen.getByTestId("hierarchy-delete-hierarchy-1"));

    await waitFor(() => expect(recordDeleteMock).toHaveBeenCalledTimes(1));
    // Read before the delete, like the levels.
    expect(getHierarchyMock.mock.invocationCallOrder[0]).toBeLessThan(
      deleteHierarchyMock.mock.invocationCallOrder[0],
    );
    const data = recordDeleteMock.mock.calls[0][3] as Record<string, unknown>;
    expect(data.date_config).toEqual(dateConfig);
    expect((data.__levels as unknown[]).length).toBe(2);
  });

  it("deletes a generated date hierarchy without recording a broken undo", async () => {
    getHierarchyMock.mockResolvedValue({
      id: "hierarchy-1",
      type: "date_embedded",
      date_config: { template: "y_m_d", source_attribute_id: "date" },
    });
    const queryClient = renderPanel();
    await screen.findByText("Geography");
    await userEvent.click(screen.getByTestId("hierarchy-delete-hierarchy-1"));

    await waitFor(() => expect(deleteHierarchyMock).toHaveBeenCalledWith("project-1", "model-1", "hierarchy-1"));
    await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    expect(recordDeleteMock).not.toHaveBeenCalled();
  });

  it("does not delete when the period date cannot be read (Bug-10884)", async () => {
    getHierarchyMock.mockRejectedValue(new Error("detail unavailable"));
    renderPanel();
    await screen.findByText("Geography");
    await userEvent.click(screen.getByTestId("hierarchy-delete-hierarchy-1"));
    expect(await screen.findByText(/detail unavailable/)).toBeTruthy();
    expect(deleteHierarchyMock).not.toHaveBeenCalled();
    expect(recordDeleteMock).not.toHaveBeenCalled();
  });

  it("fails closed when the level snapshot fails: no delete, no lossy undo (B1)", async () => {
    listLevelsMock.mockRejectedValue(new Error("network down"));
    renderPanel();

    await screen.findByText("Geography");
    await userEvent.click(screen.getByTestId("hierarchy-delete-hierarchy-1"));

    // B1 witness A: a failed snapshot must BLOCK the delete — proceeding would
    // record a header-only undo and make the drill levels permanently lost.
    await waitFor(() => expect(deleteHierarchyMock).not.toHaveBeenCalled());
    expect(recordDeleteMock).not.toHaveBeenCalled();
    // The failure is surfaced, not swallowed.
    expect(await screen.findByText(/network down/)).toBeTruthy();
  });

  it("waits for the modeller to choose a calendar before applying selected dates", async () => {
    calendarChoices.enabled = true;
    dateColumnsMock.mockResolvedValue([{ column_id: "order-date", column_name: "Order date",
      table_alias: "orders", data_type: "date", is_uda: false }]);
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText("Geography");
    await user.click(screen.getByRole("button", { name: "New" }));
    await user.click(screen.getByRole("menuitem", { name: "Date intelligence" }));
    await screen.findByText("Order date");
    await user.click(screen.getByRole("button", { name: /^Select all$/i }));
    expect(screen.getByRole("button", { name: "Set Up Selected" })).toBeDisabled();
    expect(batchCreateDateMock).not.toHaveBeenCalled();
    await user.click(screen.getByRole("combobox", { name: /Calendar table/i }));
    await user.click(screen.getByRole("option", { name: /Business dates/ }));
    expect(screen.queryByRole("combobox", { name: "Grain" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Set Up Selected" }));
    await waitFor(() => expect(batchCreateDateMock).toHaveBeenCalledWith("project-1", "model-1", {
      calendar_table_id: "chosen-calendar", column_ids: ["order-date"],
    }));
  });

  it("submits an ISO week template when the selected calendar changes to ISO", async () => {
    calendarChoices.enabled = true;
    vi.mocked(hierarchiesApi.generateDate).mockResolvedValue({
      hierarchy: { id: "shipping-weeks" },
    } as Awaited<ReturnType<typeof hierarchiesApi.generateDate>>);
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByRole("button", { name: "New" }));
    await user.click(screen.getByRole("menuitem", { name: "From Date Column" }));
    await user.type(screen.getByRole("textbox", { name: /^Name/ }), "Shipping weeks");
    await user.click(screen.getByRole("combobox", { name: "Source Table" }));
    await user.click(screen.getByRole("option", { name: "business_dates (dates)" }));
    await user.click(screen.getByRole("combobox", { name: "Source Attribute" }));
    await user.click(screen.getByRole("option", { name: "business_day (date)" }));
    await user.click(screen.getByRole("combobox", { name: "Calendar Type" }));
    await user.click(await screen.findByRole("option", { name: /ISO week/i }));
    await user.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() => expect(hierarchiesApi.generateDate).toHaveBeenCalledWith(
      "project-1", "model-1", expect.objectContaining({
        calendar_type: "iso_week", template: "y_w_d", source_attribute_id: "business-date",
      }),
    ));
  });
});
