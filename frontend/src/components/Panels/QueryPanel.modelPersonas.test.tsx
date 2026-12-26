import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { I18nContext, getMessages } from "../../i18n";
import { fieldCompatibilityApi, measuresApi, modelsApi, personasApi, queryRouterApiClient } from "../../api/client";
import { useBuilderStore, workingModelKey } from "../../store/builderStore";

// Bug-10508: the SQL panel offers a persona for each other model a
// composite's operands read, and sends the choice as /execute `model_personas`.

const executeMock = vi.fn();
const DEFAULT_MEASURES = [
  { id: "m-rev", name: "Revenue", format: "percent", composite_program: null },
  {
    id: "m-var", name: "Budget_Variance",
    composite_program: {
      operands: [
        { id: "o1", model_id: "model-1", measure_id: "m-rev" },
        { id: "o2", model_id: "model-2", measure_id: "m-bud" },
      ],
      combine: { const: 0 },
    },
  },
];
const measuresMode = { live: false };

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn().mockResolvedValue({ id: "reader" }) },
  modelsApi: { get: vi.fn().mockImplementation((_p: string, id: string) => Promise.resolve({ id, slug: "sales", deployed_version_id: "v1" })) },
  factGroupsApi: { list: vi.fn().mockResolvedValue([{ id: "group-a", name: "Group A" }, { id: "group-b", name: "Group B" }]) },
  personasApi: { list: vi.fn().mockImplementation((_p: string, id: string) => Promise.resolve([{ id: "persona-of-" + id, name: "Analyst", automatic_selection_allowed: true }])) },
  measuresApi: { list: vi.fn().mockResolvedValue([]) },
  fieldCompatibilityApi: {
    surface: vi.fn().mockImplementation(async (_p: string, id: string, scope?: { personaId?: string | null; factGroupId?: string | null }) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev", "m-var"],
      composite_operand_models: {},
    })),
  },

  queryRouterApiClient: {
    namedObjects: vi.fn().mockResolvedValue({ parameters: [], named_sets: [], named_queries: [] }),
    validate: vi.fn().mockResolvedValue({ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: []}),
    explain: vi.fn(),
    execute: (...args: unknown[]) => executeMock(...args),
  },
  savedQueriesApi: { create: vi.fn() },
}));

vi.mock("../../api/hooks", async (original) => {
  const actual = await original<typeof import("../../api/hooks")>();
  return {
    ...actual,
    useModel: () => ({ data: { slug: "sales" } }),
    useModels: () => ({ data: [{ id: "model-2", display_name: "Budget", slug: "budget" }] }),
    useMeasures: (projectId: string, modelId: string, scope?: Parameters<typeof actual.useMeasures>[2]) => {
      const live = actual.useMeasures(
        projectId,
        measuresMode.live ? modelId : "",
        scope,
      );
      return measuresMode.live ? live : { data: DEFAULT_MEASURES };
    },
  };
});

// A home or other-model persona picker: one button per picker, which chooses
// a fixed persona for its model, and one that returns it to Automatic.
vi.mock("../Persona/PersonaPicker", () => ({
  default: ({ modelId, label, onChange, onFactGroupChange }: { modelId: string; label?: string; onChange: (id: string | null) => void; onFactGroupChange?: (id: string) => void }) => (
    <div><button type="button" onClick={() => onChange(`persona-of-${modelId}`)}>{label ?? "home persona"}</button>
      <button type="button" onClick={() => onChange(null)}>automatic for {modelId}</button>
      {onFactGroupChange && <button onClick={() => onFactGroupChange("group-b")}>group for {modelId}</button>}</div>
  ),
}));
vi.mock("../Builder/PipelineDiagram", () => ({ default: () => null }));
vi.mock("../Builder/UnsavedDeployWarning", () => ({ default: () => null }));
vi.mock("../Sql/SqlQueryEditor", () => ({
  default: ({ sql, onSqlChange, onExecute, onValidate, onDryRun, executeDisabled }: { sql: string; onSqlChange: (s: string) => void; onExecute: () => void; onValidate: () => void; onDryRun: () => void; executeDisabled?: boolean }) => (
    <div>
      <textarea aria-label="sql" value={sql} onChange={(e) => onSqlChange(e.target.value)} />
      <button type="button" onClick={onExecute} disabled={executeDisabled}>run</button>
      <button onClick={onValidate}>validate scope</button><button onClick={onDryRun}>explain scope</button>
    </div>
  ),
  formatSql: (sql: string) => sql,
}));

import QueryPanel from "./QueryPanel";

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(
    <MemoryRouter initialEntries={["/projects/project-1/models/model-1"]}>
      <QueryClientProvider client={client}>
        <I18nContext.Provider value={getMessages("en")}>
          <Routes>
            <Route path="/projects/:projectId/models/:modelId" element={<QueryPanel />} />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  ) };
}

describe("Bug-10508 per-model persona in the SQL panel", () => {
  beforeEach(() => {
    measuresMode.live = false;
    executeMock.mockReset();
    executeMock.mockResolvedValue({ columns: [], rows: [], trace: { steps: [] }, security_rules_applied: [] });
    useBuilderStore.getState().reset();
    vi.mocked(personasApi.list).mockReset().mockImplementation(async (_p, id) => [{id: "persona-of-" + id, name: "Analyst", automatic_selection_allowed: true}] as never);
    vi.mocked(measuresApi.list).mockReset().mockResolvedValue([] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockReset().mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev", "m-var"],
      composite_operand_models: {},
    }) as never);
  });

  it("copies the saved name of each service-supplied time variant", async () => {
    measuresMode.live = true;
    vi.mocked(measuresApi.list).mockResolvedValue([
      { id: "base", name: "revenue" },
      { id: "comparison", name: "revenue_comparison", variant_of_measure_id: "base", variant_kind: "prior_year" },
      { id: "next", name: "next_period_sales", variant_of_measure_id: "base", variant_kind: "lead" },
    ] as never);
    const user = userEvent.setup();
    renderPanel();
    await user.click(await screen.findByRole("button", { name: /Time variants of revenue/ }));
    await user.click(await screen.findByRole("button", { name: "prior_year" }));
    expect(await navigator.clipboard.readText()).toBe("revenue_comparison");
    await user.click(screen.getByRole("button", { name: "lead" }));
    expect(await navigator.clipboard.readText()).toBe("next_period_sales");
  });

  it("requires an explicit home choice when the owner refuses Automatic for the home model", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      id === "model-1" ? [{id: "persona-of-" + id, name: "One", automatic_selection_allowed: false}, {id: "other", name: "Two"}]
        : [{id: "persona-of-" + id, name: "Other model", automatic_selection_allowed: true}]
    ) as never);
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT budget_variance FROM sales"}});
    await waitFor(() => expect(personasApi.list).toHaveBeenCalledWith("project-1", "model-1", expect.objectContaining({forAudience: true})));
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    expect(screen.getByText("run")).toBeDisabled();
    fireEvent.click(screen.getByText("run"));
    expect(executeMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("home persona"));
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    executeMock.mockRejectedValueOnce({response: {status: 403, data: {detail: "Please select your assigned persona"}}});
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalled());
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
    expect(executeMock.mock.calls[0][1]).toBe("persona-of-model-1");
    await screen.findByText("Please select your assigned persona");
    expect(useBuilderStore.getState().workingSelections[workingModelKey("project-1", "model-1")]?.personaId).toBe("persona-of-model-1");
  });

  it("leaves an operand model's refused Automatic to the router and sends the operand choice once made", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      id === "model-2" ? [{id: "persona-of-" + id, name: "One", automatic_selection_allowed: false}, {id: "other", name: "Two"}]
        : [{id: "persona-of-" + id, name: "Home", automatic_selection_allowed: true}]
    ) as never);
    executeMock.mockRejectedValueOnce({response: {status: 403, data: {detail: "Please select your Budget persona"}}});
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT budget_variance FROM sales"}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await screen.findByText("Please select your Budget persona");
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
    fireEvent.click(screen.getByText("Persona for Budget"));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(2));
    expect(executeMock.mock.calls[1][0].model_personas).toEqual({"model-2": "persona-of-model-2"});
    expect(executeMock.mock.calls[1][1]).toBeNull();
  });

  // Bug-11796: older model services omit the optional Automatic verdict.
  it.each([
    ["model-1", true], ["model-1", false],
  ] as const)("executes Automatic with legacy rows for %s, default persona=%s", async (legacyModelId, hasDefault) => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      {id: "persona-of-" + id, name: "One", applies_by_default: hasDefault,
        ...(id === legacyModelId ? {} : {automatic_selection_allowed: true})},
      {id: "other-" + id, name: "Two", applies_by_default: false},
    ] as never);
    renderPanel();
    const sql = "SELECT budget_variance FROM sales";
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: sql}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).toMatchObject({raw_query: sql});
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
    expect(executeMock.mock.calls[0][1]).toBeNull();
  });

  it("shows the server's Automatic refusal for legacy rows and lets the user choose a persona", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      {id: "persona-of-" + id, name: "One", applies_by_default: false},
    ] as never);
    executeMock.mockRejectedValueOnce({response: {status: 403, data: {detail: "Please select your assigned persona"}}});
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT Revenue FROM sales"}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await screen.findByText("Please select your assigned persona");
    expect(executeMock).toHaveBeenCalledTimes(1);
    expect(executeMock.mock.calls[0][1]).toBeNull();
    expect(useBuilderStore.getState().workingSelections[workingModelKey("project-1", "model-1")]?.personaId ?? null).toBeNull();
    fireEvent.click(screen.getByText("home persona"));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(2));
    expect(executeMock.mock.calls[1][1]).toBe("persona-of-model-1");
  });

  it("keeps Automatic executable when the owner marks a default among several personas", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      {id: "persona-of-" + id, name: "Default", applies_by_default: true, automatic_selection_allowed: true},
      {id: "other-" + id, name: "Other"},
    ] as never);
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT budget_variance FROM sales"}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalled());
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
  });

  it("keeps unrestricted Automatic executable for home and operand models without a default persona", async () => {
    // Bug-10571 / G2-R1-01: a successful resolver result may have no persona.
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      {id: "persona-of-" + id, name: "One", applies_by_default: false, automatic_selection_allowed: true},
      {id: "other-" + id, name: "Two", applies_by_default: false, automatic_selection_allowed: true},
    ] as never);
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT budget_variance FROM sales"}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalled());
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
    expect(executeMock.mock.calls[0][1]).toBeNull();
  });

  it("previews an audience-excluded persona when the server authorizes it", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, opts) =>
      (opts?.forAudience ? [] : [{ id: "authoring-only", name: "Authoring only", automatic_selection_allowed: false }]) as never);
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", { personaId: "authoring-only" }));
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT Revenue FROM sales"}});
    await waitFor(() => expect(personasApi.list).toHaveBeenCalledWith("project-1", "model-1", {forAudience: false, principalKey: expect.any(String)}));
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][1]).toBe("authoring-only");
    expect(screen.queryByText("persona.scopeNotReady")).toBeNull();
  });

  it("shows the backend refusal for an audience-excluded persona when preview is not permitted", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, _m, opts) =>
      (opts?.forAudience ? [] : [{ id: "authoring-only", name: "Authoring only", automatic_selection_allowed: false }]) as never);
    executeMock.mockRejectedValueOnce({response: {status: 403, data: {detail: "Preview is not permitted"}}});
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", { personaId: "authoring-only" }));
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT Revenue FROM sales"}});
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][1]).toBe("authoring-only");
    await screen.findByText("Preview is not permitted");
  });

  it("formats a bound alias and leaves an expression named like the measure raw", async () => {
    executeMock.mockResolvedValueOnce({
      columns: ["Revenue", "ratio"], rows: [{ Revenue: 12.5, ratio: 0.125 }],
      measure_formats: { ratio: { format: "percent_2dp" } }, trace: { steps: [] }, security_rules_applied: [],
      execution_ms: 1, rows_returned: 1, bytes_processed: 0, route_type: "source",
    });
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {
      target: { value: "SELECT Revenue * 100 AS Revenue, Revenue AS ratio FROM sales" },
    });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    expect(await screen.findByText("12.50%")).toBeInTheDocument();
    expect(screen.getByText("12.5")).toBeInTheDocument();
  });

  it("looks as today for a single-model query", async () => {
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT Revenue FROM sales" } });
    expect(screen.queryByTestId("model-persona-pickers")).toBeNull();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).not.toHaveProperty("model_personas");
  });

  it("offers the other model's persona for a multi-model query and sends it", async () => {
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT budget_variance FROM sales" } });
    expect(screen.getByTestId("model-persona-pickers")).toBeInTheDocument();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("Persona for Budget"));
    fireEvent.click(screen.getByText("home persona"));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    const [body, personaId] = executeMock.mock.calls[0];
    expect(body.model_personas).toEqual({ "model-2": "persona-of-model-2" });
    expect(personaId).toBe("persona-of-model-1");
  });
});
describe("shared scope reaches the SQL request, not only the selector", () => {
  it("forwards home and foreign groups without rewriting operand metadata", async () => {
    useBuilderStore.getState().reset();
    executeMock.mockReset().mockResolvedValue({ columns: [], rows: [], trace: { steps: [] } });
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT budget_variance FROM sales" } });
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("group for model-1"));
    fireEvent.click(screen.getByText("group for model-2"));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalled());
    expect(executeMock.mock.calls[0][0]).toMatchObject({
      fact_group_id: "group-b", model_fact_groups: { "model-2": "group-b" },
    });
  });

  it("does not execute a deleted choice and ignores an old response after a scope switch", async () => {
    useBuilderStore.getState().reset();
    executeMock.mockReset();
    let finish!: (result: any) => void;
    executeMock.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalled());
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", { factGroupId: "deleted" }));
    fireEvent.click(screen.getByText("run"));
    expect(executeMock).toHaveBeenCalledTimes(1);
    await act(async () => { finish({ columns: ["old-secret"], rows: [{ "old-secret": 42 }], trace: { steps: [] } }); });
    expect(screen.queryByText("old-secret")).not.toBeInTheDocument();
  });
});
describe("all SQL entry callbacks use current choices", () => {
  it("forwards complete scope on validation, explain and named-object discovery", async () => {
    useBuilderStore.getState().reset();
    vi.mocked(queryRouterApiClient.validate).mockReset().mockResolvedValue({ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: []} as never);
    vi.mocked(queryRouterApiClient.explain).mockReset().mockResolvedValue({trace: {steps: []}} as never);
    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT budget_variance FROM sales"}});
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => {
      useBuilderStore.getState().setWorkingSelection("project-1", "model-1", {personaId: "persona-of-model-1", factGroupId: "group-a"});
      useBuilderStore.getState().setWorkingSelection("project-1", "model-2", {personaId: "persona-of-model-2", factGroupId: "group-b"});
    });
    await waitFor(() => expect(queryRouterApiClient.namedObjects).toHaveBeenLastCalledWith("model-1", expect.objectContaining({
      factGroupId: "group-a", modelPersonas: {"model-2": "persona-of-model-2"}, modelFactGroups: {"model-2": "group-b"}, deployedVersionId: "v1", principalKey: expect.any(String),
    })));
    fireEvent.click(screen.getByText("validate scope"));
    await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenCalledWith(expect.objectContaining({fact_group_id: "group-a", model_personas: {"model-2": "persona-of-model-2"}, model_fact_groups: {"model-2": "group-b"}}), "persona-of-model-1"));
    fireEvent.click(screen.getByText("explain scope"));
    await waitFor(() => expect(queryRouterApiClient.explain).toHaveBeenCalledWith(expect.objectContaining({fact_group_id: "group-a", model_fact_groups: {"model-2": "group-b"}}), "persona-of-model-1"));
  });
});
describe("scoped manual and saved execution requires the current owner verdict", () => {
  beforeEach(() => {
    useBuilderStore.getState().reset();
    executeMock.mockReset().mockResolvedValue({columns: [], rows: [], trace: {steps: []}});
    vi.mocked(queryRouterApiClient.validate).mockReset().mockResolvedValue({ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: []} as never);
  });

  it("refuses manual SQL and saved Play without an execute call when the owner refuses the selected group", async () => {
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("group for model-1"));
    vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: false, errors: ["Group does not cover this query"], warnings: [], requested_measures: [], requested_dimensions: []} as never);
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT excluded FROM sales"}});
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(screen.getAllByText("Group does not cover this query")[0]).toBeInTheDocument());
    expect(executeMock).not.toHaveBeenCalled();
    act(() => useBuilderStore.getState().setPendingSql("SELECT excluded_saved FROM sales"));
    await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
      expect.objectContaining({raw_query: "SELECT excluded_saved FROM sales", fact_group_id: "group-b"}), null));
    expect(executeMock).not.toHaveBeenCalled();
  });

  it("does not execute after a delayed positive verdict for old SQL or another current group", async () => {
    let finish!: (value: any) => void;
    vi.mocked(queryRouterApiClient.validate).mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("group for model-1"));
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT Revenue FROM sales"}});
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(finish).toBeDefined());
    fireEvent.change(screen.getByLabelText("sql"), {target: {value: "SELECT other FROM sales"}});
    await act(async () => finish({ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: []}));
    expect(executeMock).not.toHaveBeenCalled();

    vi.mocked(queryRouterApiClient.validate).mockImplementationOnce(() => new Promise(resolve => {finish = resolve;}));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenCalledTimes(2));
    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-1", {factGroupId: "group-a"}));
    await act(async () => finish({ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: []}));
    expect(executeMock).not.toHaveBeenCalled();
  });
});

describe("first required foreign persona discovery for composites", () => {
  beforeEach(() => {
    measuresMode.live = true;
    useBuilderStore.getState().reset();
    executeMock.mockReset().mockResolvedValue({ columns: [], rows: [], trace: { steps: [] }, security_rules_applied: [] });
    vi.mocked(queryRouterApiClient.validate).mockReset().mockResolvedValue({ ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: [] } as never);
    vi.mocked(queryRouterApiClient.explain).mockReset().mockResolvedValue({ trace: { steps: [] } } as never);
    vi.mocked(personasApi.list).mockReset();
    vi.mocked(measuresApi.list).mockReset();
    vi.mocked(fieldCompatibilityApi.surface).mockReset();
  });

  afterEach(() => {
    measuresMode.live = false;
  });

  it("exposes the foreign persona picker when a composite is withheld from the initial catalogue and executes after selection", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      id === "model-2"
        ? [
            { id: "persona-of-model-2", name: "Planning", automatic_selection_allowed: false },
            { id: "finance", name: "Finance", automatic_selection_allowed: false },
          ]
        : [{ id: "persona-of-model-1", name: "Sales", automatic_selection_allowed: true }]
    ) as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev"],
      composite_operand_models: { "m-payback": ["model-2"] },
    }) as never);
    vi.mocked(measuresApi.list).mockImplementation(async (_p, _m, _signal, scope) => (
      scope?.modelPersonas?.["model-2"] === "persona-of-model-2"
        ? [
            { id: "m-rev", name: "Revenue", composite_program: null },
            { id: "m-payback", name: "payback", composite_program: null },
          ]
        : [{ id: "m-rev", name: "Revenue", composite_program: null }]
    ) as never);

    renderPanel();
    const foreignButton = await screen.findByText("Persona for Budget");
    expect(screen.getByText("run")).toBeEnabled();

    fireEvent.click(foreignButton);
    await waitFor(() =>
      expect(measuresApi.list).toHaveBeenCalledWith(
        "project-1",
        "model-1",
        expect.anything(),
        expect.objectContaining({ modelPersonas: { "model-2": "persona-of-model-2" } }),
      ),
    );

    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT payback FROM sales" } });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).toMatchObject({
      raw_query: "SELECT payback FROM sales",
      model_personas: { "model-2": "persona-of-model-2" },
    });
  });

  it("defers scoped catalogue reads until a multi-persona viewer selects a home persona, then discovers foreign operands", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      [
        { id: "persona-of-" + id, name: "Primary", automatic_selection_allowed: false },
        { id: "other-" + id, name: "Secondary", automatic_selection_allowed: false },
      ]
    ) as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev"],
      composite_operand_models: { "m-payback": ["model-2"] },
    }) as never);
    vi.mocked(measuresApi.list).mockImplementation(async (_p, _m, _signal, scope) => {
      if (!scope?.personaId) {
        throw { response: { status: 403, data: { detail: "You have multiple personas assigned — please select one" } } };
      }
      return (scope?.modelPersonas?.["model-2"]
        ? [
            { id: "m-rev", name: "Revenue", composite_program: null },
            { id: "m-payback", name: "payback", composite_program: null },
          ]
        : [{ id: "m-rev", name: "Revenue", composite_program: null }]) as never;
    });

    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    expect(measuresApi.list).not.toHaveBeenCalled();
    expect(screen.getByText("run")).toBeDisabled();

    fireEvent.click(screen.getByText("home persona"));
    const foreignButton = await screen.findByText("Persona for Budget");
    fireEvent.click(foreignButton);
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT payback FROM sales" } });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());

    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).toMatchObject({
      model_personas: { "model-2": "persona-of-model-2" },
    });
    expect(executeMock.mock.calls[0][1]).toBe("persona-of-model-1");
  });

  it("offers the first Budget persona for SQL that reads an Automatic-bound composite only through a Named Query", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      { id: "default-" + id, name: "Default", applies_by_default: true, automatic_selection_allowed: true },
      { id: "persona-of-" + id, name: "Alternate", applies_by_default: false, automatic_selection_allowed: true },
    ] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev", "m-payback"],
      composite_operand_models: { "m-payback": ["model-2"] },
    }) as never);
    vi.mocked(measuresApi.list).mockResolvedValue([
      { id: "m-rev", name: "Revenue", composite_program: null },
      { id: "m-payback", name: "payback", composite_program: null },
    ] as never);
    const sql = "SELECT * FROM @BoardSummary";

    renderPanel();
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: sql } });
    fireEvent.click(await screen.findByText("Persona for Budget"));
    expect(useBuilderStore.getState().workingSelections[workingModelKey("project-1", "model-2")]?.personaId).toBe("persona-of-model-2");
    const chosen = { raw_query: sql, model_personas: { "model-2": "persona-of-model-2" } };
    fireEvent.click(screen.getByText("validate scope"));
    await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(expect.objectContaining(chosen), null));
    fireEvent.click(screen.getByText("explain scope"));
    await waitFor(() => expect(queryRouterApiClient.explain).toHaveBeenLastCalledWith(expect.objectContaining(chosen), null));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).toMatchObject(chosen);

    fireEvent.click(screen.getByText("automatic for model-2"));
    expect(screen.getByText("Persona for Budget")).toBeInTheDocument();
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(2));
    expect(executeMock.mock.calls[1][0]).toMatchObject({ raw_query: sql });
    expect(executeMock.mock.calls[1][0]).not.toHaveProperty("model_personas");
  });

  it("sends a withdrawn operand choice, keeps home-only SQL runnable, and lets governed binding refuse the composite until the choice is replaced", async () => {
    let budgetPersonas = [
      { id: "persona-of-model-2", name: "Planning", automatic_selection_allowed: false },
      { id: "finance", name: "Finance", automatic_selection_allowed: false },
    ];
    const assigned = (id?: string) => budgetPersonas.some((p) => p.id === id);
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      id === "model-2" ? budgetPersonas : [{ id: "persona-of-model-1", name: "Sales", automatic_selection_allowed: true }]
    ) as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v1",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev"],
      composite_operand_models: { "m-payback": ["model-2"] },
    }) as never);
    // The governed catalogue lists the composite only while its operand choice binds.
    vi.mocked(measuresApi.list).mockImplementation(async (_p, _m, _signal, scope) => (
      assigned(scope?.modelPersonas?.["model-2"])
        ? [
            { id: "m-rev", name: "Revenue", composite_program: null },
            { id: "m-payback", name: "payback", composite_program: null },
          ]
        : [{ id: "m-rev", name: "Revenue", composite_program: null }]
    ) as never);
    // The router's binder refuses the composite under an operand choice it cannot bind.
    vi.mocked(queryRouterApiClient.validate).mockImplementation(async (body) => (
      /payback/i.test(body.raw_query) && !assigned(body.model_personas?.["model-2"])
        ? { ok: false, errors: ["Budget persona is not assigned to you"], warnings: [], requested_measures: [], requested_dimensions: [] }
        : { ok: true, errors: [], warnings: [], requested_measures: [], requested_dimensions: [] }
    ) as never);

    const { client } = renderPanel();
    fireEvent.click(await screen.findByText("Persona for Budget"));
    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT payback FROM sales" } });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
    expect(executeMock.mock.calls[0][0]).toMatchObject({ model_personas: { "model-2": "persona-of-model-2" } });

    // The modeller withdraws the chosen Budget persona; the model stays accessible.
    budgetPersonas = [{ id: "finance", name: "Finance", automatic_selection_allowed: false }];
    await act(async () => { await client.invalidateQueries({ queryKey: ["personas"] }); });
    await act(async () => { await client.invalidateQueries({ queryKey: ["measures"] }); });

    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT Revenue FROM sales" } });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("validate scope"));
    await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
      expect.objectContaining({ raw_query: "SELECT Revenue FROM sales", model_personas: { "model-2": "persona-of-model-2" } }), null));
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(2));
    expect(executeMock.mock.calls[1][0]).toMatchObject({
      raw_query: "SELECT Revenue FROM sales", model_personas: { "model-2": "persona-of-model-2" },
    });

    fireEvent.change(screen.getByLabelText("sql"), { target: { value: "SELECT payback FROM sales" } });
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    expect(screen.getByText("Persona for Budget")).toBeInTheDocument();
    fireEvent.click(screen.getByText("run"));
    expect(await screen.findAllByText(/Budget persona is not assigned to you/)).not.toHaveLength(0);
    expect(executeMock).toHaveBeenCalledTimes(2);

    act(() => useBuilderStore.getState().setWorkingSelection("project-1", "model-2", { personaId: "finance" }));
    await waitFor(() => expect(screen.getByText("run")).toBeEnabled());
    fireEvent.click(screen.getByText("run"));
    await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(3));
    expect(executeMock.mock.calls[2][0]).toMatchObject({ raw_query: "SELECT payback FROM sales", model_personas: { "model-2": "finance" } });
  });

  it("runs saved SQL with a retained operand choice while discovery and that model's metadata are pending, and keeps the answer when the metadata arrives", async () => {
    const defaultModel = vi.mocked(modelsApi.get).getMockImplementation()!;
    let answerBudget!: () => void;
    const budgetAnswered = new Promise<void>((resolve) => { answerBudget = resolve; });
    vi.mocked(modelsApi.get).mockImplementation(async (projectId, id) => {
      if (id === "model-2") await budgetAnswered;
      return defaultModel(projectId, id);
    });
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      { id: "persona-of-" + id, name: "Sales", automatic_selection_allowed: true },
    ] as never);
    // Discovery never answers: the retained choice must not depend on it.
    vi.mocked(fieldCompatibilityApi.surface).mockReturnValue(new Promise(() => {}) as never);
    vi.mocked(measuresApi.list).mockResolvedValue([{ id: "m-rev", name: "Revenue", composite_program: null }] as never);
    let finish!: (result: unknown) => void;
    executeMock.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));

    try {
      renderPanel();
      await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
      act(() => {
        useBuilderStore.getState().setWorkingSelection("project-1", "model-2", { personaId: "finance", factGroupId: "group-b" });
        useBuilderStore.getState().setPendingSql("SELECT payback FROM sales");
      });
      const scope = { model_personas: { "model-2": "finance" }, model_fact_groups: { "model-2": "group-b" } };
      await waitFor(() => expect(executeMock).toHaveBeenCalledTimes(1));
      expect(queryRouterApiClient.validate).toHaveBeenCalledWith(
        expect.objectContaining({ raw_query: "SELECT payback FROM sales", ...scope }), null);
      expect(executeMock.mock.calls[0][0]).toMatchObject({ raw_query: "SELECT payback FROM sales", ...scope });
      expect(useBuilderStore.getState().pendingSql).toBeNull();
      expect(modelsApi.get).toHaveBeenCalledWith("project-1", "model-2");

      // The operand metadata arriving is not a scope change: the answer stays.
      await act(async () => { answerBudget(); });
      await act(async () => {
        finish({ columns: ["payback_total"], rows: [{ payback_total: 7 }], trace: { steps: [] }, security_rules_applied: [] });
      });
      expect(await screen.findByText("payback_total")).toBeInTheDocument();

      fireEvent.click(screen.getByText("explain scope"));
      await waitFor(() => expect(queryRouterApiClient.explain).toHaveBeenCalledWith(expect.objectContaining(scope), null));
    } finally {
      vi.mocked(modelsApi.get).mockImplementation(defaultModel);
    }
  });

  it("ignores an operand discovery answer for an obsolete deployment", async () => {
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => [
      { id: "persona-of-" + id, name: "Planning", automatic_selection_allowed: false },
      { id: "finance-" + id, name: "Finance", automatic_selection_allowed: false },
    ] as never);
    vi.mocked(fieldCompatibilityApi.surface).mockImplementation(async (_p, id, scope) => ({
      model_id: id,
      deployed_version_id: "v0",
      persona_id: scope?.personaId ?? null,
      fact_group_id: scope?.factGroupId ?? null,
      measures: ["m-rev"],
      composite_operand_models: { "m-payback": ["model-2"] },
    }) as never);
    vi.mocked(measuresApi.list).mockResolvedValue([{ id: "m-rev", name: "Revenue", composite_program: null }] as never);

    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    fireEvent.click(screen.getByText("home persona"));
    await waitFor(() => expect(fieldCompatibilityApi.surface).toHaveBeenCalledWith(
      "project-1", "model-1", expect.objectContaining({ personaId: "persona-of-model-1", includeCompositeOperands: true }),
      expect.anything(),
    ));
    // Let the discovery answer settle before checking that nothing used it.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(screen.queryByText("Persona for Budget")).toBeNull();
    expect(measuresApi.list).not.toHaveBeenCalled();
  });
});
