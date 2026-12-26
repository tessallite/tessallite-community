/**
 * F-029-14 — the scratchpad data_type control must be a select over the six
 * supported types, not a free-text field. A free-text value rendered a raw
 * i18n key (``scratchpad.dataType.<value>``) in the table; constraining it to
 * a fixed list prevents that.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";

vi.mock("../../api/client", () => ({
  authApi: {me: vi.fn().mockResolvedValue({id: "reader"})},
  modelsApi: {
    get: vi.fn().mockResolvedValue({id: "model-1", slug: "sales", deployed_version_id: "v1"}),
    list: vi.fn().mockResolvedValue([]),
  },
  personasApi: {list: vi.fn().mockResolvedValue([{id: "persona"}])},
  factGroupsApi: {list: vi.fn().mockResolvedValue([{id: "sales"}, {id: "cost"}])},
  measuresApi: {list: vi.fn().mockResolvedValue([])},
  fieldCompatibilityApi: {
    surface: vi.fn().mockResolvedValue({
      model_id: "model-1", deployed_version_id: "v1", persona_id: null, fact_group_id: null,
      measures: [], composite_operand_models: {},
    }),
  },
  queryRouterApiClient: {validate: vi.fn().mockResolvedValue({ok: true})},
  scratchpadApi: {
    list: vi.fn().mockResolvedValue([]),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
  },
}));

vi.mock("../Confirm", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

import { fieldCompatibilityApi, modelsApi, personasApi, queryRouterApiClient, scratchpadApi } from "../../api/client";
import { useBuilderStore } from "../../store/builderStore";
import ScratchpadPanel from "./ScratchpadPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<ScratchpadPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ScratchpadPanel data_type select (F-029-14)", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  it("offers the six supported data types in a select", async () => {
    const user = userEvent.setup();
    renderPanel();
    // Open the create dialog.
    await user.click(await screen.findByText("New"));
    // The Data Type field is a MUI select (role combobox), not a textbox.
    const combo = await within(await screen.findByRole("dialog")).findByRole("combobox");
    await user.click(combo);
    const listbox = await screen.findByRole("listbox");
    const options = within(listbox).getAllByRole("option");
    // numeric, integer, string, boolean, date, timestamp
    expect(options).toHaveLength(6);
    const values = options.map((o) => o.getAttribute("data-value"));
    expect(values).toEqual([
      "numeric",
      "integer",
      "string",
      "boolean",
      "date",
      "timestamp",
    ]);
  });
});

describe("ScratchpadPanel save-failure message (Bug-8162)", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  async function submitAndReadError(err: unknown): Promise<string> {
    const user = userEvent.setup();
    vi.mocked(scratchpadApi.create).mockRejectedValueOnce(err);
    renderPanel();
    await user.click(await screen.findByText("New"));
    await user.type(screen.getByLabelText(/Name \(slug\)/), "m1");
    await user.type(screen.getByLabelText(/Expression/), "amount * 0.9");
    await user.click(screen.getByRole("button", { name: "Create" }));
    return (await screen.findByRole("alert")).textContent ?? "";
  }

  it("says 'could not be reached, retry' on a 503, not 'your expression is wrong'", async () => {
    // Bug-8162: the server now REFUSES to save while the query validator is
    // unreachable. Rendering the server's raw detail (or a generic "save
    // failed") would leave a modeller believing their CORRECT expression was
    // rejected. The 503 is what tells the two apart.
    const text = await submitAndReadError({
      response: {
        status: 503,
        data: { detail: "validator_unavailable: the query validator ..." },
      },
    });
    expect(text).toContain("could not be reached");
    expect(text).toContain("has not been rejected");
    // The raw server diagnostic must not leak into the UI.
    expect(text).not.toContain("validator_unavailable:");
  });

  it("still shows the server's verdict when the expression really is wrong", async () => {
    // The other half of Bug-8162: a real rejection must keep reading as a
    // rejection, or an implementation that says "retry" to everything passes.
    const text = await submitAndReadError({
      response: {
        status: 400,
        data: {
          detail: "Expression is not valid for this model: unknown column no_such_col",
        },
      },
    });
    expect(text).toContain("unknown column no_such_col");
    expect(text).not.toContain("could not be reached");
  });

  it("forwards keyword string literals and quoted identifiers to the backend validation owner", async () => {
    const user = userEvent.setup();
    vi.mocked(scratchpadApi.create).mockResolvedValueOnce({} as never);
    const expression = `SUM(CASE WHEN status = 'UPDATE' AND region = 'UNION' AND note = 'a -- b' THEN "update" ELSE 0 END)`;
    renderPanel();
    await user.click(await screen.findByText("New"));
    await user.type(screen.getByLabelText(/Name \(slug\)/), "quoted_ok");
    await user.type(screen.getByLabelText(/Expression/), expression);
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(scratchpadApi.create).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ name: "quoted_ok", expression }),
    ));
  });
});

describe("scratchpad scoped write barriers", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  it("refuses a rejected draft and discards a positive verdict after the group changes", async () => {
    const user = userEvent.setup();
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {personaId: "persona", factGroupId: "sales"}));
    await user.click(await screen.findByText("New"));
    await user.type(screen.getByLabelText(/Name \(slug\)/), "margin");
    await user.type(screen.getByLabelText(/Expression/), "SUM(amount)");
    vi.mocked(queryRouterApiClient.validate).mockResolvedValueOnce({ok: false, errors: ["Outside selected group"]});
    await user.click(screen.getByRole("button", {name: "Create"}));
    expect(await screen.findByText(/Outside selected group/)).toBeInTheDocument();
    expect(scratchpadApi.create).not.toHaveBeenCalled();

    let resolve!: (value: unknown) => void;
    vi.mocked(queryRouterApiClient.validate).mockImplementationOnce(() => new Promise(done => {resolve = done;}));
    await user.click(screen.getByRole("button", {name: "Create"}));
    await waitFor(() => expect(resolve).toBeTypeOf("function"));
    expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(expect.objectContaining({
      model_id: "model-1", persona_id: "persona", fact_group_id: "sales",
    }), "persona");
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "cost"}));
    await act(async () => resolve({ok: true}));
    expect(scratchpadApi.create).not.toHaveBeenCalled();
    // Bug-11143: the refusal names its cause, not "load a deployed model".
    expect(await screen.findByText(/The selected view changed/)).toBeInTheDocument();
    expect(screen.queryByText(/Load a deployed model/)).toBeNull();

    vi.mocked(scratchpadApi.create).mockResolvedValueOnce({} as never);
    await user.click(await screen.findByRole("button", {name: "Create"}));
    await waitFor(() => expect(scratchpadApi.create).toHaveBeenCalledWith("proj-1", "model-1",
      expect.objectContaining({expression: "SUM(amount)"}), expect.objectContaining({
        personaId: "persona", factGroupId: "cost", deployedVersionId: "v1",
      })));
  });

  it("keeps an excluded personal expression visible but cannot edit or delete it", async () => {
    const measure = {id: "private", name: "margin", display_name: null, expression: "SUM(cost)", data_type: "numeric"};
    vi.mocked(scratchpadApi.list).mockResolvedValueOnce([measure] as never);
    vi.mocked(queryRouterApiClient.validate).mockResolvedValueOnce({ok: false, errors: ["Excluded"]});
    const user = userEvent.setup();
    renderPanel();
    await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
    act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "model-1", {factGroupId: "sales"}));
    const row = await screen.findByText("margin");
    await waitFor(() => expect(row.closest("tr")).toHaveAttribute("aria-disabled", "true"));
    const actions = within(row.closest("tr")!).getAllByRole("button");
    for (const button of actions) expect(button).toBeDisabled();
    expect(scratchpadApi.update).not.toHaveBeenCalled();
    expect(scratchpadApi.delete).not.toHaveBeenCalled();
  });
});

describe("scratchpad working persona", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  it.each([
    ["Automatic is refused", false],
    ["Automatic is permitted", true],
  ])("keeps the persona picker after a choice and rebinds personal expressions per persona when %s", async (_case, automatic) => {
    const user = userEvent.setup();
    vi.mocked(personasApi.list).mockResolvedValue([
      {id: "p-one", name: "Sales", automatic_selection_allowed: automatic},
      {id: "p-two", name: "Finance", automatic_selection_allowed: automatic},
    ] as never);
    vi.mocked(scratchpadApi.list).mockResolvedValue([
      {id: "private", name: "margin", display_name: null, expression: "SUM(cost)", data_type: "numeric"},
    ] as never);
    try {
      renderPanel();
      const picker = await screen.findByRole("combobox", {name: /persona/i});
      await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));
      await user.click(picker);
      await user.click(await screen.findByRole("option", {name: "Sales"}));
      await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
        expect.objectContaining({persona_id: "p-one"}), "p-one"));

      await user.click(screen.getByRole("combobox", {name: /persona/i}));
      await user.click(await screen.findByRole("option", {name: "Finance"}));
      await waitFor(() => expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
        expect.objectContaining({persona_id: "p-two"}), "p-two"));
    } finally {
      vi.mocked(personasApi.list).mockResolvedValue([{id: "persona"}] as never);
      vi.mocked(scratchpadApi.list).mockResolvedValue([] as never);
    }
  });
});

describe("scratchpad operand personas of a composite", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  it("offers the Budget persona while Automatic binds the composite, and refuses only expressions that read a withdrawn choice", async () => {
    const user = userEvent.setup();
    const budgetPersonas = [
      {id: "planning", name: "Planning", automatic_selection_allowed: true},
      {id: "finance", name: "Finance", automatic_selection_allowed: true},
    ];
    vi.mocked(personasApi.list).mockImplementation(async (_p, id) => (
      id === "foreign" ? budgetPersonas : [{id: "persona", name: "Sales", automatic_selection_allowed: true}]
    ) as never);
    vi.mocked(fieldCompatibilityApi.surface).mockResolvedValue({
      model_id: "model-1", deployed_version_id: "v1", persona_id: null, fact_group_id: null,
      measures: ["m-pay"], measure_names: ["payback"], composite_operand_models: {"m-pay": ["foreign"]},
    } as never);
    vi.mocked(scratchpadApi.list).mockResolvedValue([
      {id: "plain", name: "margin", display_name: null, expression: "SUM(amount)", data_type: "numeric"},
      {id: "uses-budget", name: "payback_ratio", display_name: null, expression: "SUM(payback)", data_type: "numeric"},
    ] as never);
    // The router's binder refuses the composite under a Budget persona it cannot bind.
    vi.mocked(queryRouterApiClient.validate).mockImplementation(async (body) => {
      const choice = body.model_personas?.foreign;
      return /payback/.test(body.raw_query) && choice && !budgetPersonas.some((p) => p.id === choice)
        ? {ok: false, errors: ["Budget persona is not assigned to you"]} : {ok: true};
    });
    const row = (name: string) => screen.getByText(name).closest("tr")!;
    try {
      renderPanel();
      const picker = await screen.findByRole("combobox", {name: /Persona for foreign/});
      await waitFor(() => expect(picker).not.toHaveAttribute("aria-disabled", "true"));

      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "foreign", {personaId: "withdrawn"}));
      await screen.findByText("payback_ratio");
      await waitFor(() => expect(row("margin")).toHaveAttribute("aria-disabled", "false"));
      await waitFor(() => expect(row("payback_ratio")).toHaveAttribute("aria-disabled", "true"));
      expect(queryRouterApiClient.validate).toHaveBeenCalledWith(
        expect.objectContaining({model_personas: {foreign: "withdrawn"}}), undefined);

      await user.click(screen.getByRole("combobox", {name: /Persona for foreign/}));
      await user.click(await screen.findByRole("option", {name: "Finance"}));
      await waitFor(() => expect(row("payback_ratio")).toHaveAttribute("aria-disabled", "false"));
      expect(row("margin")).toHaveAttribute("aria-disabled", "false");
      expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
        expect.objectContaining({model_personas: {foreign: "finance"}}), undefined);
    } finally {
      vi.mocked(personasApi.list).mockResolvedValue([{id: "persona"}] as never);
      vi.mocked(fieldCompatibilityApi.surface).mockResolvedValue({
        model_id: "model-1", deployed_version_id: "v1", persona_id: null, fact_group_id: null,
        measures: [], composite_operand_models: {},
      } as never);
      vi.mocked(scratchpadApi.list).mockResolvedValue([] as never);
      vi.mocked(queryRouterApiClient.validate).mockResolvedValue({ok: true});
    }
  });
});

describe("scratchpad with a retained choice on an unrelated model", () => {
  beforeEach(() => { vi.clearAllMocks(); useBuilderStore.getState().reset(); });

  it("validates and saves home-only expressions while that model's metadata is pending", async () => {
    const user = userEvent.setup();
    // The Budget model is no operand of this model; its metadata never answers.
    vi.mocked(modelsApi.get).mockImplementation(async (_p, id) => (id === "unrelated" ? new Promise(() => {})
      : {id: "model-1", slug: "sales", deployed_version_id: "v1"}) as never);
    vi.mocked(scratchpadApi.list).mockResolvedValue([
      {id: "plain", name: "margin", display_name: null, expression: "SUM(amount)", data_type: "numeric"},
    ] as never);
    vi.mocked(scratchpadApi.create).mockResolvedValue({} as never);
    try {
      renderPanel();
      await waitFor(() => expect(useBuilderStore.getState().workingPrincipal).not.toBeNull());
      act(() => useBuilderStore.getState().setWorkingSelection("proj-1", "unrelated", {personaId: "planner"}));
      const row = await screen.findByText("margin");
      await waitFor(() => expect(row.closest("tr")).toHaveAttribute("aria-disabled", "false"));
      expect(queryRouterApiClient.validate).toHaveBeenCalledWith(
        expect.objectContaining({model_personas: {unrelated: "planner"}}), undefined);
      expect(modelsApi.get).toHaveBeenCalledWith("proj-1", "unrelated");

      await user.click(screen.getByText("New"));
      await user.type(screen.getByLabelText(/Name \(slug\)/), "net");
      await user.type(screen.getByLabelText(/Expression/), "SUM(net)");
      await user.click(screen.getByRole("button", {name: "Create"}));
      await waitFor(() => expect(scratchpadApi.create).toHaveBeenCalledWith("proj-1", "model-1",
        expect.objectContaining({expression: "SUM(net)"}), expect.objectContaining({modelPersonas: {unrelated: "planner"}})));
      expect(queryRouterApiClient.validate).toHaveBeenLastCalledWith(
        expect.objectContaining({model_personas: {unrelated: "planner"}}), undefined);
    } finally {
      vi.mocked(modelsApi.get).mockResolvedValue({id: "model-1", slug: "sales", deployed_version_id: "v1"} as never);
      vi.mocked(scratchpadApi.list).mockResolvedValue([] as never);
    }
  });
});
