/**
 * F-029-03 — saved-query delete must be confirmed and never fire on a single
 * mis-click, and API errors must surface the server ``detail`` (not the raw
 * axios message). Regression for the panel that wired the delete icon directly
 * to the mutation with no confirm dialog.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, waitForElementToBeRemoved, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const deleteMock = vi.fn();
const confirmMock = vi.fn();
const createMock = vi.fn();
const validateMock = vi.fn();
const listMock = vi.fn();

vi.mock("../../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/client")>();
  return {
    default: actual.default,
    queryRouterApiClient: {validate: (...args: unknown[]) => validateMock(...args)},
    authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
    modelsApi: {
      get: vi.fn().mockResolvedValue({deployed_version_id: "v1"}),
      list: vi.fn().mockResolvedValue([{ id: "foreign", display_name: "Budget", slug: "budget" }]),
    },
    personasApi: {list: vi.fn().mockResolvedValue([{ id: "narrow" }])},
    factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales"}, {id: "cost"}])},
    measuresApi: {list: vi.fn().mockResolvedValue([])},
    fieldCompatibilityApi: {
      surface: vi.fn().mockImplementation(async (_p: string, id: string, scope?: { personaId?: string | null; factGroupId?: string | null }) => ({
        model_id: id,
        deployed_version_id: "v1",
        persona_id: scope?.personaId ?? null,
        fact_group_id: scope?.factGroupId ?? null,
        measures: [],
        composite_operand_models: {},
      })),
    },
    savedQueriesApi: {
      list: (...args: unknown[]) => listMock(...args),
      create: (...args: unknown[]) => createMock(...args),
      update: actual.savedQueriesApi.update,
      delete: (...args: unknown[]) => deleteMock(...args),
    },
  };
});

const queriesData = [
  {
    id: "q1",
    model_id: "model-1",
    name: "Top accounts",
    description: "shared",
    query_text: "SELECT 1",
    query_type: "sql",
    created_by: "owner@example.com",
    is_shared: true,
    is_owner: true,
    can_edit: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  },
];

vi.mock("../Confirm", () => ({
  useConfirm: () => confirmMock,
}));

import api, { fieldCompatibilityApi, measuresApi, modelsApi, personasApi } from "../../api/client";
import { useBuilderStore } from "../../store/builderStore";
import SavedQueriesPanel from "./SavedQueriesPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<SavedQueriesPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("SavedQueriesPanel", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    validateMock.mockReset();
    deleteMock.mockReset();
    confirmMock.mockReset();
    createMock.mockReset();
    listMock.mockReset().mockResolvedValue(queriesData);
    vi.mocked(personasApi.list).mockReset().mockResolvedValue([{ id: "narrow" }] as never);
    vi.mocked(measuresApi.list).mockReset().mockResolvedValue([] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockReset().mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: [],
      composite_operand_models: {},
    }) as never);
  });

  it("asks for confirmation before deleting and does nothing on cancel", async () => {
    confirmMock.mockResolvedValue(false);
    renderPanel();
    await screen.findByText("Top accounts");
    const delBtn = (await screen.findAllByRole("button")).find((b) =>
      b.querySelector('[data-testid="DeleteIcon"]'),
    )!;
    await userEvent.click(delBtn);
    expect(confirmMock).toHaveBeenCalledTimes(1);
    expect(deleteMock).not.toHaveBeenCalled();
  });

  it("deletes only after the user confirms", async () => {
    confirmMock.mockResolvedValue(true);
    deleteMock.mockResolvedValue(undefined);
    renderPanel();
    await screen.findByText("Top accounts");
    const delBtn = (await screen.findAllByRole("button")).find((b) =>
      b.querySelector('[data-testid="DeleteIcon"]'),
    )!;
    await userEvent.click(delBtn);
    await waitFor(() =>
      expect(deleteMock).toHaveBeenCalledWith("proj-1", "model-1", "q1", expect.objectContaining({
        personaId: null, factGroupId: null,
      })),
    );
  });

  it("surfaces the API detail message on a failed delete", async () => {
    confirmMock.mockResolvedValue(true);
    deleteMock.mockRejectedValue({
      response: { data: { detail: "Only the query owner or a modeler can modify this saved query" } },
    });
    renderPanel();
    await screen.findByText("Top accounts");
    const delBtn = (await screen.findAllByRole("button")).find((b) =>
      b.querySelector('[data-testid="DeleteIcon"]'),
    )!;
    await userEvent.click(delBtn);
    expect(
      await screen.findByText(
        "Only the query owner or a modeler can modify this saved query",
      ),
    ).toBeInTheDocument();
  });

  it("shows shared state and lets a new query default personal or opt in", async () => {
    createMock.mockRejectedValueOnce({ response: { data: {
      detail: [{ msg: "Expected one SELECT" }, { msg: "Name too long" }],
    } } }).mockResolvedValue(undefined);
    renderPanel();

    expect(await screen.findByText("Shared")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "New" }));
    const share = screen.getByRole("checkbox", {
      name: "Share",
    });
    expect(share).not.toBeChecked();

    await userEvent.type(screen.getByLabelText("Name"), "My query");
    await userEvent.type(screen.getByLabelText("SQL"), "SELECT 1");
    await userEvent.click(share);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Expected one SELECT; Name too long");
    expect(screen.getByLabelText("SQL")).toHaveValue("SELECT 1");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await waitFor(() =>
      expect(createMock).toHaveBeenCalledWith(
        "proj-1",
        "model-1",
        expect.objectContaining({ is_shared: true }),
      ),
    );
  });

  it("patches shared-query SQL only when the modeller changes it", async () => {
    let query = { ...queriesData[0], is_owner: false };
    listMock.mockImplementation(async () => [query]);
    const patches: unknown[] = [];
    const originalAdapter = api.defaults.adapter;
    api.defaults.adapter = async (config) => {
      expect(config.method).toBe("patch");
      expect(config.url).toBe("/api/v1/projects/proj-1/models/model-1/saved-queries/q1");
      const patch = JSON.parse(config.data);
      patches.push(patch);
      query = { ...query, ...patch };
      return { data: query, status: 200, statusText: "OK", headers: {}, config };
    };

    async function editQuery(name: string) {
      await screen.findByText(name);
      await userEvent.click(screen.getByRole("button", { name: "Edit" }));
      return screen.getByRole("dialog");
    }

    async function saveQuery(dialog: HTMLElement) {
      const closed = waitForElementToBeRemoved(dialog);
      await userEvent.click(within(dialog).getByRole("button", { name: "Update" }));
      await closed;
    }

    try {
      renderPanel();
      const rename = await editQuery("Top accounts");
      expect(within(rename).getByLabelText("SQL")).toHaveValue("SELECT 1");
      await userEvent.clear(within(rename).getByLabelText("Name"));
      await userEvent.type(within(rename).getByLabelText("Name"), "Renamed accounts");
      await saveQuery(rename);
      expect(patches).toEqual([{ name: "Renamed accounts", description: "shared" }]);

      const edit = await editQuery("Renamed accounts");
      const sql = within(edit).getByLabelText("SQL");
      await userEvent.clear(sql);
      await userEvent.type(sql, "SELECT 2");
      await saveQuery(edit);
      expect(patches[1]).toEqual({
        name: "Renamed accounts", description: "shared", query_text: "SELECT 2",
      });
    } finally {
      api.defaults.adapter = originalAdapter;
    }
  });

  it("clears the previous persona's query definitions and ignores a late library response", async () => {
    type Rows = typeof queriesData;
    let deliverNarrow!: (rows: Rows) => void;
    let deliverBroad!: (rows: Rows) => void;
    const lateNarrow = new Promise<Rows>(resolve => { deliverNarrow = resolve; });
    const nextBroad = new Promise<Rows>(resolve => { deliverBroad = resolve; });
    let returningToBroad = false;
    listMock.mockImplementation((_project, _model, scope) => {
      if (scope?.personaId === "narrow") return lateNarrow;
      return returningToBroad ? nextBroad : Promise.resolve([{ ...queriesData[0], is_owner: false }]);
    });
    renderPanel();
    await screen.findByText("Top accounts");
    const edit = screen.getAllByRole("button").find(button => button.querySelector('[data-testid="EditIcon"]'))!;
    await userEvent.click(edit);
    expect(await screen.findByDisplayValue("SELECT 1")).toBeInTheDocument();
    const choose = (personaId: string | null) => act(() => {
      useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId });
    });
    choose("narrow");
    expect(screen.queryByText("Top accounts")).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue("SELECT 1")).not.toBeInTheDocument();
    await waitFor(() => expect(listMock.mock.lastCall?.[2]).toMatchObject({ personaId: "narrow" }));
    const signal = listMock.mock.lastCall?.[3] as AbortSignal;
    returningToBroad = true;
    choose(null);
    expect(screen.queryByText("Top accounts")).not.toBeInTheDocument();
    expect(signal.aborted).toBe(true);
    await act(async () => deliverBroad([{ ...queriesData[0], name: "New broad query" }]));
    await screen.findByText("New broad query");
    await act(async () => deliverNarrow([{ ...queriesData[0], name: "Stale narrow query" }]));
    expect(screen.queryByText("Stale narrow query")).not.toBeInTheDocument();
  });

  it("refreshes the library under the selected foreign persona and group", async () => {
    listMock.mockImplementation((_project, _model, scope) =>
      scope?.modelPersonas?.foreign === "narrow" && scope?.modelFactGroups?.foreign === "cost" ? queriesData : [],
    );
    renderPanel();
    await waitFor(() => expect(listMock).toHaveBeenCalled());
    expect(screen.queryByText("Top accounts")).not.toBeInTheDocument();
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "foreign", {
      personaId: "narrow", factGroupId: "cost",
    }));
    await screen.findByText("Top accounts");
  });

  it("does not hand excluded or stale saved SQL to the auto-run consumer", async () => {
    renderPanel();
    await screen.findByText("Top accounts");
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    await screen.findByText("Top accounts");
    const run = (await screen.findAllByRole("button")).find(button => button.querySelector('[data-testid="PlayArrowIcon"]'))!;
    validateMock.mockResolvedValueOnce({ok: false, errors: ["Outside group"]});
    await userEvent.click(run);
    expect(await screen.findByText("Outside group")).toBeInTheDocument();
    expect(useBuilderStore.getState().pendingSql).toBeNull();
    let resolve!: (value: unknown) => void;
    validateMock.mockImplementationOnce(() => new Promise(done => {resolve = done;}));
    await userEvent.click(run);
    await waitFor(() => expect(resolve).toBeTypeOf("function"));
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "cost"}));
    await act(async () => resolve({ok: true}));
    expect(useBuilderStore.getState().pendingSql).toBeNull();
    expect(validateMock).toHaveBeenCalledWith(expect.objectContaining({fact_group_id: "sales", raw_query: "SELECT 1"}), null);

    validateMock.mockResolvedValueOnce({ok: true});
    await userEvent.click(await screen.findByRole("button", { name: "Open in Query panel" }));
    await waitFor(() => expect(useBuilderStore.getState().pendingSql).toBe("SELECT 1"));
  });

  it("refuses a stored query with an unknown type before opening the SQL editor", async () => {
    listMock.mockResolvedValue([{ ...queriesData[0], query_type: "unknown" }]);
    renderPanel();
    await userEvent.click(await screen.findByRole("button", { name: "Open in Query panel" }));
    expect(await screen.findByText(/unsupported query type/)).toBeInTheDocument();
    expect(useBuilderStore.getState().pendingSql).toBeNull();
  });

  it("runs shared DAX under the selected scope and displays each result table", async () => {
    const dax = 'DEFINE VAR amount = 1 EVALUATE ROW("First", amount) EVALUATE ROW("Second", IF(amount < 2, 42))';
    listMock.mockResolvedValue([{
      ...queriesData[0], name: "Shared DAX report", query_text: dax, query_type: "dax",
      is_owner: false, can_edit: false,
    }]);
    renderPanel();
    await screen.findByText("Shared DAX report");
    act(() => {
      const store = useBuilderStore.getState();
      store.setWorkingSelection("proj-1", "model-1", { personaId: "narrow", factGroupId: "sales" });
      store.setWorkingSelection("proj-1", "foreign", { personaId: "foreign-persona", factGroupId: "cost" });
    });
    const rowset = (label: string, value: string) => `
      <root xmlns="urn:schemas-microsoft-com:xml-analysis:rowset">
        <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:sql="urn:schemas-microsoft-com:xml-sql">
          <xs:complexType name="row"><xs:sequence>
            <xs:element name="_x005B_value_x005D_" sql:field="[${label}]"/>
          </xs:sequence></xs:complexType>
        </xs:schema>
        <row><_x005B_value_x005D_>${value}</_x005B_value_x005D_></row>
      </root>`;
    const adapter = api.defaults.adapter;
    api.defaults.adapter = async (config) => {
      expect(config.url).toBe("/api/v1/xmla");
      expect(Object.fromEntries(config.params)).toEqual({
        model_id: "model-1", persona_id: "narrow", fact_group_id: "sales",
        model_persona: "foreign:foreign-persona", model_fact_group: "foreign:cost",
      });
      const request = new DOMParser().parseFromString(config.data, "application/xml");
      expect(request.getElementsByTagNameNS("*", "Statement")[0]?.textContent).toBe(dax);
      expect(request.getElementsByTagNameNS("*", "Catalog")[0]?.textContent).toBe("model-1");
      const data = `<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
        <soap:Body><ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
          <results xmlns="http://schemas.microsoft.com/analysisservices/2003/xmla-multipleresults">
            ${rowset("First", "9007199254740993")}${rowset("Second", "42")}
          </results>
        </return></ExecuteResponse></soap:Body></soap:Envelope>`;
      return { data, status: 200, statusText: "OK", headers: {}, config };
    };
    try {
      await userEvent.click(await screen.findByRole("button", { name: "Run DAX" }));
      const dialog = within(await screen.findByRole("dialog", { name: "Shared DAX report" }));
      expect(dialog.getByRole("columnheader", { name: "[First]" })).toBeInTheDocument();
      expect(dialog.getByRole("cell", { name: "9007199254740993" })).toBeInTheDocument();
      expect(dialog.getByRole("columnheader", { name: "[Second]" })).toBeInTheDocument();
      expect(dialog.getByRole("cell", { name: "42" })).toBeInTheDocument();
      expect(validateMock).not.toHaveBeenCalled();
      expect(useBuilderStore.getState().pendingSql).toBeNull();

      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", { personaId: null }));
      expect(screen.queryByRole("dialog", { name: "Shared DAX report" })).not.toBeInTheDocument();
    } finally {
      api.defaults.adapter = adapter;
    }
  });

  it("keeps home-only saved SQL and DAX listed and runnable while a retained choice's unrelated model metadata is pending", async () => {
    const user = userEvent.setup();
    const dax = 'EVALUATE ROW("Revenue", 1)';
    listMock.mockResolvedValue([queriesData[0], {
      ...queriesData[0], id: "q-dax", name: "Revenue DAX", query_text: dax, query_type: "dax", is_owner: false, can_edit: false,
    }]);
    validateMock.mockResolvedValue({ ok: true });
    // The Budget model is no operand of this model; its metadata never answers.
    vi.mocked(modelsApi.get).mockImplementation(async (_p, id) =>
      (id === "unrelated" ? new Promise(() => {}) : { deployed_version_id: "v1" }) as never);
    const adapter = api.defaults.adapter;
    api.defaults.adapter = async (config) => {
      expect(Object.fromEntries(config.params)).toMatchObject({ model_id: "model-1", model_persona: "unrelated:planner" });
      const data = `<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
        <soap:Body><ExecuteResponse xmlns="urn:schemas-microsoft-com:xml-analysis"><return>
          <root xmlns="urn:schemas-microsoft-com:xml-analysis:rowset">
            <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:sql="urn:schemas-microsoft-com:xml-sql">
              <xs:complexType name="row"><xs:sequence>
                <xs:element name="_x005B_Revenue_x005D_" sql:field="[Revenue]"/>
              </xs:sequence></xs:complexType>
            </xs:schema>
            <row><_x005B_Revenue_x005D_>17</_x005B_Revenue_x005D_></row>
          </root>
        </return></ExecuteResponse></soap:Body></soap:Envelope>`;
      return { data, status: 200, statusText: "OK", headers: {}, config };
    };
    try {
      renderPanel();
      await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "unrelated", { personaId: "planner" }));
      await waitFor(() => expect(listMock).toHaveBeenLastCalledWith("proj-1", "model-1",
        expect.objectContaining({ modelPersonas: { unrelated: "planner" } }), expect.anything()));
      await screen.findByText("Top accounts");
      expect(modelsApi.get).toHaveBeenCalledWith("proj-1", "unrelated");

      await user.click(screen.getByRole("button", { name: "Open in Query panel" }));
      await waitFor(() => expect(useBuilderStore.getState().pendingSql).toBe("SELECT 1"));
      expect(validateMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ raw_query: "SELECT 1", model_personas: { unrelated: "planner" } }), null);

      await user.click(screen.getByRole("button", { name: "Run DAX" }));
      const dialog = within(await screen.findByRole("dialog", { name: "Revenue DAX" }));
      expect(dialog.getByRole("cell", { name: "17" })).toBeInTheDocument();
    } finally {
      api.defaults.adapter = adapter;
      vi.mocked(modelsApi.get).mockResolvedValue({ deployed_version_id: "v1" } as never);
    }
  });

  describe("operand personas of a composite", () => {
    const revenue = { ...queriesData[0], id: "q-rev", name: "Revenue report", query_text: "SELECT revenue FROM sales" };
    const payback = { ...queriesData[0], id: "q-pay", name: "Payback report", query_text: "SELECT payback FROM sales" };
    const budgetPersonas = [
      { id: "planning", name: "Planning", automatic_selection_allowed: true },
      { id: "finance", name: "Finance", automatic_selection_allowed: true },
    ];
    beforeEach(() => {
      listMock.mockResolvedValue([revenue, payback]);
      vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
        id === "foreign" ? budgetPersonas : [{ id: "narrow", name: "Sales", automatic_selection_allowed: true }]
      ) as never);
      // The home scope binds the composite under Automatic for its Budget operand.
      vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
        model_id: id, deployed_version_id: "v1",
        persona_id: scope?.personaId ?? null, fact_group_id: scope?.factGroupId ?? null,
        measures: ["m-pay"], measure_names: ["payback"],
        composite_operand_models: { "m-pay": ["foreign"] },
      }) as never);
      // The router's binder refuses the composite under a Budget persona it cannot bind.
      validateMock.mockImplementation(async (body: { raw_query: string; model_personas?: Record<string, string> }) => {
        const choice = body.model_personas?.foreign;
        return /payback/.test(body.raw_query) && choice && !budgetPersonas.some((p) => p.id === choice)
          ? { ok: false, errors: ["Budget persona is not assigned to you"] } : { ok: true };
      });
    });
    const openButtons = () => screen.getAllByRole("button", { name: "Open in Query panel" });

    it("offers the alternate Budget persona while Automatic binds the composite, and validates saved SQL under it", async () => {
      const user = userEvent.setup();
      renderPanel();
      const picker = await screen.findByRole("combobox", { name: /Persona for Budget/ });
      await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
      await user.click(picker);
      await user.click(await screen.findByRole("option", { name: "Finance" }));
      await waitFor(() => expect(listMock).toHaveBeenLastCalledWith("proj-1", "model-1",
        expect.objectContaining({ modelPersonas: { foreign: "finance" } }), expect.anything()));
      await screen.findByText("Payback report");
      await waitFor(() => expect(openButtons()[1]).toBeEnabled());
      await user.click(openButtons()[1]);
      await waitFor(() => expect(useBuilderStore.getState().pendingSql).toBe("SELECT payback FROM sales"));
      expect(validateMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ raw_query: "SELECT payback FROM sales", model_personas: { foreign: "finance" } }), null);

      await user.click(screen.getByRole("combobox", { name: /Persona for Budget/ }));
      await user.click(await screen.findByRole("option", { name: /Automatic/ }));
      await waitFor(() => expect(useBuilderStore.getState().workingSelections[JSON.stringify(["proj-1", "foreign"])]?.personaId).toBeNull());
      expect(screen.getByRole("combobox", { name: /Persona for Budget/ })).toBeInTheDocument();
    });

    it("keeps saved SQL that does not read a withdrawn Budget persona runnable and refuses only the composite query", async () => {
      const user = userEvent.setup();
      renderPanel();
      await screen.findByText("Revenue report");
      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "foreign", { personaId: "withdrawn" }));
      await screen.findByText("Payback report");
      await waitFor(() => expect(openButtons()[0]).toBeEnabled());
      await user.click(openButtons()[0]);
      await waitFor(() => expect(useBuilderStore.getState().pendingSql).toBe("SELECT revenue FROM sales"));
      expect(validateMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ raw_query: "SELECT revenue FROM sales", model_personas: { foreign: "withdrawn" } }), null);

      act(() => useBuilderStore.getState().setPendingSql(null));
      await user.click(openButtons()[1]);
      expect(await screen.findByText("Budget persona is not assigned to you")).toBeInTheDocument();
      expect(useBuilderStore.getState().pendingSql).toBeNull();

      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "foreign", { personaId: "finance" }));
      await screen.findByText("Payback report");
      await waitFor(() => expect(openButtons()[1]).toBeEnabled());
      await user.click(openButtons()[1]);
      await waitFor(() => expect(useBuilderStore.getState().pendingSql).toBe("SELECT payback FROM sales"));
    });
  });

  it.each([
    ["Automatic is refused", false],
    ["Automatic is permitted", true],
  ])("keeps the persona picker for a viewer with several personas and reloads the library per choice when %s", async (_case, automatic) => {
    const user = userEvent.setup();
    vi.mocked(personasApi.list).mockResolvedValue([
      { id: "p-one", name: "Sales", automatic_selection_allowed: automatic },
      { id: "p-two", name: "Finance", automatic_selection_allowed: automatic },
    ] as never);
    listMock.mockImplementation(async (_p, _m, scope) =>
      scope?.personaId === "p-one" ? queriesData
        : scope?.personaId === "p-two" ? [{ ...queriesData[0], id: "q2", name: "Finance accounts" }] : [],
    );

    renderPanel();
    const picker = await screen.findByRole("combobox", { name: /persona/i });
    await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
    if (!automatic) {
      expect(listMock).not.toHaveBeenCalled();
      expect(measuresApi.list).not.toHaveBeenCalled();
    }

    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: "Sales" }));
    expect(await screen.findByText("Top accounts")).toBeInTheDocument();
    expect(listMock).toHaveBeenLastCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ personaId: "p-one" }),
      expect.anything(),
    );

    await user.click(screen.getByRole("combobox", { name: /persona/i }));
    await user.click(await screen.findByRole("option", { name: "Finance" }));
    expect(await screen.findByText("Finance accounts")).toBeInTheDocument();
    expect(screen.queryByText("Top accounts")).toBeNull();
    expect(listMock).toHaveBeenLastCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ personaId: "p-two" }),
      expect.anything(),
    );
  });
});
