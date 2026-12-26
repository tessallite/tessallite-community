import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, cleanup, act, within, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ConfirmProvider } from "../Confirm";
import enMessages, { I18nContext, loadLocale } from "../../i18n";
import {
  parseParameterFilterRows,
  serializeFilterRows,
} from "./PersonasPanel";

const usePersonasMock = vi.fn();
const useMeasuresMock = vi.fn();
const useDimensionsMock = vi.fn();
const useHierarchiesMock = vi.fn();
const useDataTagsMock = vi.fn();
const useParametersMock = vi.fn();
const preflightMock = vi.fn().mockResolvedValue({ collisions: [] });
const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const listMock = vi.fn();
const getAccessPolicyMock = vi.fn().mockResolvedValue({ require_persona: false, can_edit: true });
const setAccessPolicyMock = vi.fn();
const getRestrictionsMock = vi.fn();
const setRestrictionsMock = vi.fn();

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  usePersonas: (...args: unknown[]) => usePersonasMock(...args),
  useMeasures: (...args: unknown[]) => useMeasuresMock(...args),
  useDimensions: (...args: unknown[]) => useDimensionsMock(...args),
  useHierarchies: (...args: unknown[]) => useHierarchiesMock(...args),
  useDataTags: (...args: unknown[]) => useDataTagsMock(...args),
  useParameters: (...args: unknown[]) => useParametersMock(...args),
}));

vi.mock("../../api/client", () => ({
  modelsApi: { get: vi.fn() },
  personasApi: {
    list: (...args: unknown[]) => listMock(...args),
    getAccessPolicy: (...args: unknown[]) => getAccessPolicyMock(...args),
    setAccessPolicy: (...args: unknown[]) => setAccessPolicyMock(...args),
    create: (...args: unknown[]) => createMock(...args),
    update: (...args: unknown[]) => updateMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
    parameterCollisionPreflight: (...args: unknown[]) => preflightMock(...args),
  },
  dataTagsApi: {
    getPersonaRestrictions: (...args: unknown[]) => getRestrictionsMock(...args),
    setPersonaRestrictions: (...args: unknown[]) => setRestrictionsMock(...args),
  },
}));

import PersonasPanel from "./PersonasPanel";

function renderPanel({ messages = enMessages, canAuthor = true, readOnly = false } = {}) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryDefaults(["models"], { staleTime: Infinity });
  qc.setQueryData(["models", "proj-1", "model-1"], { caller_can_author: canAuthor });
  return render(
    <I18nContext.Provider value={messages}>
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
            <Routes>
              <Route
                path="/p/:projectId/m/:modelId"
                element={<PersonasPanel readOnly={readOnly} />}
              />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>
    </I18nContext.Provider>,
  );
}

describe("PersonasPanel", () => {
  // Bug-6677: MUI Dialog/Select transitions fire real setTimeout callbacks at
  // unpredictable times under full-suite CPU contention. This causes async
  // setState calls to leak across test boundaries, producing intermittent
  // failures (pass in isolation, fail under parallel vitest). Fake timers give
  // deterministic control; afterEach flushes remaining timers before React
  // cleanup to prevent setState-after-unmount.
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    usePersonasMock.mockReset();
    useMeasuresMock.mockReset();
    useDimensionsMock.mockReset();
    useHierarchiesMock.mockReset();
    useDataTagsMock.mockReset();
    useParametersMock.mockReset();
    preflightMock.mockClear();
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    getRestrictionsMock.mockReset();
    setRestrictionsMock.mockReset();
    getRestrictionsMock.mockResolvedValue([]);
    setRestrictionsMock.mockResolvedValue([]);

    useMeasuresMock.mockReturnValue({ data: [], isLoading: false });
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    useHierarchiesMock.mockReturnValue({ data: [], isLoading: false });
    useDataTagsMock.mockReturnValue({ data: [], isLoading: false });
    useParametersMock.mockReturnValue({ data: [], isLoading: false });
    // F-026-04: authoring controls now require an editor role (and not
    // read-only). These tests exercise the modeller authoring path.
    window.localStorage.setItem("user_role", "modeler");
  });

  afterEach(() => {
    act(() => { vi.runOnlyPendingTimers(); });
    cleanup();
    vi.useRealTimers();
    window.localStorage.removeItem("user_role");
  });

  it("keeps policy details and preflight requests behind the model permission", () => {
    usePersonasMock.mockReturnValue({ data: [{ name: "Internal policy" }], isLoading: false });
    getAccessPolicyMock.mockClear();

    renderPanel({ canAuthor: false });

    expect(screen.getByRole("alert")).toHaveTextContent(/modeller access is required/i);
    expect(screen.queryByText("Internal policy")).toBeNull();
    expect(getAccessPolicyMock).not.toHaveBeenCalled();
    expect(preflightMock).not.toHaveBeenCalled();
  });

  it("shows empty-state when there are no personas", () => {
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });

    renderPanel();

    expect(
      screen.getByText(/no personas yet/i),
    ).toBeInTheDocument();
  });

  it("offers a retry when the persona list fails to load", async () => {
    const retry = vi.fn();
    usePersonasMock.mockReturnValue({ isLoading: false, isError: true, refetch: retry });
    renderPanel();

    expect(screen.getByText(/personas could not be loaded/i)).toBeVisible();
    expect(screen.queryByText(/no personas yet/i)).toBeNull();
    const alert = screen.getByText(/personas could not be loaded/i).closest('[role="alert"]')!;
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it.each(["en", "ar", "fr", "es"])("keeps the persona requirement until confirmed in %s", async (locale) => {
    const user = userEvent.setup();
    const messages = await loadLocale(locale);
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    let required = true;
    getAccessPolicyMock.mockImplementation(async () => ({ require_persona: required, can_edit: true }));
    setAccessPolicyMock.mockImplementation(async (_project, _model, value: boolean) => {
      required = value;
      return { require_persona: required };
    });

    try {
      const panel = renderPanel({ messages });
      const policy = await screen.findByRole("checkbox", { name: messages["personas.requirePersona"] });
      expect(policy).toBeChecked();
      expect(preflightMock).toHaveBeenCalledWith("proj-1", "model-1");
      await user.click(policy);
      expect(await screen.findByText(messages["personas.clearAccessPolicyTitle"])).toBeVisible();
      expect(screen.getByText(messages["personas.clearAccessPolicyMessage"])).toBeVisible();
      await user.click(await screen.findByRole("button", {
        name: messages["confirm.defaultCancel"] ?? enMessages["confirm.defaultCancel"],
      }));
      expect(policy).toBeChecked();
      expect(required).toBe(true);

      await user.click(policy);
      await user.click(await screen.findByRole("button", { name: messages["personas.clearAccessPolicyButton"] }));
      await waitFor(() => expect(policy).not.toBeChecked());
      expect(required).toBe(false);

      panel.unmount();
      getAccessPolicyMock.mockRejectedValueOnce(new Error("Policy unavailable"));
      renderPanel({ messages });
      expect(await screen.findByRole("alert")).toHaveTextContent(messages["personas.accessPolicyLoadFailed"]);
    } finally {
      getAccessPolicyMock.mockResolvedValue({ require_persona: false, can_edit: true });
      setAccessPolicyMock.mockReset();
    }
  });

  it("keeps persona editing available while withholding policy changes from an unbound administrator", async () => {
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    window.localStorage.setItem("user_role", "tenant_admin");
    getAccessPolicyMock.mockResolvedValueOnce({ require_persona: true, can_edit: false });
    await act(async () => { renderPanel(); });
    expect(screen.getByRole("button", { name: /new persona/i })).toBeEnabled();
    expect(screen.queryByRole("checkbox", { name: /require a persona/i })).not.toBeInTheDocument();
  });

  it.each(["structured", "advanced"])("sends an exact integer in a new %s filter", async (mode) => {
    const user = userEvent.setup();
    const { default: api, personasApi } = await vi.importActual<typeof import("../../api/client")>("../../api/client");
    const adapter = api.defaults.adapter;
    const dim = "ddd7d79d-ef62-4449-b74f-f4f96ba70fbe";
    const mapping = `{"${dim}":9007199254740993}`;
    const writes: string[] = [];
    api.defaults.adapter = async (config) => {
      writes.push(config.data);
      return { config, status: 201, statusText: "Created", headers: {}, data: `{"id":"new-id","default_filters":${mapping}}` };
    };
    try {
      createMock.mockImplementation(personasApi.create);
      usePersonasMock.mockReturnValue({ data: [], isLoading: false });
      useDimensionsMock.mockReturnValue({ data: [{ id: dim, name: "Account" }] });
      renderPanel();
      await user.click(screen.getByRole("button", { name: /new persona/i }));
      fireEvent.change(screen.getByLabelText(/^name/i), { target: { value: "Sales" } });
      fireEvent.change(screen.getByLabelText(/^slug/i), { target: { value: "sales" } });
      if (mode === "structured") {
        await user.click(screen.getByRole("button", { name: /add filter/i }));
        fireEvent.click(screen.getByLabelText(enMessages["personas.filterJsonValue"]));
        fireEvent.change(screen.getByLabelText(/^value$/i), { target: { value: "9007199254740993" } });
      } else {
        const advanced = screen.getByLabelText(/advanced json/i);
        fireEvent.change(advanced, { target: { value: "9007199254740993" } });
        expect(screen.getByText(enMessages["personas.errorJsonInvalid"])).toBeVisible();
        fireEvent.change(advanced, { target: { value: mapping } });
      }
      await user.click(screen.getByRole("button", { name: /^create$/i }));
      await waitFor(() => expect(screen.queryByRole("button", { name: /^create$/i })).toBeNull());
      expect(writes).toHaveLength(1);
      expect(writes[0]).toContain(`"default_filters":${mapping}`);
    } finally {
      api.defaults.adapter = adapter;
    }
  });

  it("creates a persona via the API on Save", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    createMock.mockResolvedValue({
      id: "new-id",
      model_id: "model-1",
      slug: "sales",
      name: "Sales",
      description: null,
      included_measure_ids: [],
      included_dimension_ids: [],
      included_hierarchy_ids: [],
      audience_roles: [],
      default_filters: {},
      includes_hidden_columns: false,
      created_at: "2026-04-24T00:00:00Z",
      updated_at: "2026-04-24T00:00:00Z",
    });

    renderPanel();

    await user.click(screen.getByRole("button", { name: /new persona/i }));
    await user.type(screen.getByLabelText(/^name/i), "Sales");
    await user.type(screen.getByLabelText(/^slug/i), "sales");
    await user.click(screen.getByRole("button", { name: /^create$/i }));

    await waitFor(() => {
      expect(createMock).toHaveBeenCalledTimes(1);
    });
    expect(createMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ name: "Sales", slug: "sales" }),
    );
  });

  it("keeps an invalid parameter draft with its localized reason and saves the corrected values", async () => {
    const user = userEvent.setup();
    const localizedNumberError = "Saisissez un nombre fini.";
    const localizedJsonError = "Saisissez du JSON valide.";
    const localizedPrecisionError = "Saisissez un nombre qui peut être enregistré exactement.";
    const regionId = "ddd7d79d-ef62-4449-b74f-f4f96ba70fbe";
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    useDimensionsMock.mockReturnValue({
      data: [{ id: regionId, name: "region", display_name: "Region" }],
      isLoading: false,
    });
    useParametersMock.mockReturnValue({
      data: [
        { id: "minimum", name: "@minimum", param_type: "number", default_value: null },
        { id: "maximum", name: "@maximum", param_type: "number", default_value: null },
      ],
      isLoading: false,
    });
    createMock.mockResolvedValue({});
    renderPanel({ messages: {
      ...enMessages,
      "personas.parameterErrorNumber": localizedNumberError,
      "personas.parameterErrorJson": localizedJsonError,
      "personas.filterErrorNumberPrecision": localizedPrecisionError,
    } });

    await user.click(screen.getByRole("button", { name: /new persona/i }));
    await user.type(screen.getByLabelText(/^name/i), "Sales");
    await user.type(screen.getByLabelText(/^slug/i), "sales");
    await user.type(screen.getByRole("combobox", { name: /audience roles/i }), "sales_analyst{Enter}");
    await user.click(screen.getByRole("button", { name: /add filter/i }));
    const region = screen.getByLabelText(/^value$/i);
    fireEvent.change(region, { target: { value: "EMEA" } });
    const addOverride = screen.getByRole("button", { name: /add parameter override/i });
    await user.click(addOverride);
    const minimum = screen.getAllByLabelText(/^value$/i)[1];
    fireEvent.change(minimum, { target: { value: "4" } });
    await user.click(addOverride);
    const maximum = screen.getAllByLabelText(/^value$/i)[2];
    fireEvent.change(maximum, { target: { value: "8" } });
    fireEvent.change(minimum, { target: { value: "true" } });

    expect(screen.getByText(localizedNumberError)).toBeVisible();
    expect(minimum).toHaveValue("true");
    const create = screen.getByRole("button", { name: /^create$/i });
    expect(create).toBeDisabled();
    // Another edit keeps the unfinished value and its reason.
    fireEvent.change(maximum, { target: { value: "10000000000000000" } });
    expect(minimum).toHaveValue("true");
    expect(screen.getByText(localizedNumberError)).toBeVisible();
    expect(create).toBeDisabled();

    fireEvent.change(minimum, { target: { value: "{" } });
    expect(screen.getByText(localizedJsonError)).toBeVisible();
    expect(create).toBeDisabled();
    fireEvent.change(minimum, { target: { value: "9007199254740993e0" } });
    expect(screen.getByText(localizedPrecisionError)).toBeVisible();
    expect(create).toBeDisabled();
    fireEvent.change(minimum, { target: { value: "5" } });
    expect(screen.queryByText(localizedNumberError)).toBeNull();
    expect(screen.queryByText(localizedJsonError)).toBeNull();
    const advanced = screen.getByLabelText(/advanced json/i);
    const corrected = { [regionId]: "EMEA", "@minimum": 5, "@maximum": 10000000000000000 };
    fireEvent.change(advanced, { target: { value: '{"@minimum": 9007199254740993e0}' } });
    expect(screen.getByText(localizedPrecisionError)).toBeVisible();
    await user.click(create);
    expect(createMock).not.toHaveBeenCalled();
    fireEvent.change(advanced, { target: { value: JSON.stringify(corrected) } });
    await user.click(create);
    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith("proj-1", "model-1", expect.objectContaining({
      default_filters: corrected,
    }));
  });

  it("sends no dimension permissions as its own setting, with an empty list", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    createMock.mockResolvedValue({});

    renderPanel();

    await user.click(screen.getByRole("button", { name: /new persona/i }));
    await user.type(screen.getByLabelText(/^name/i), "Totals");
    await user.type(screen.getByLabelText(/^slug/i), "totals");
    await user.click(screen.getByLabelText(/no dimension permissions/i));
    // It narrows what is visible, so the audience warning appears.
    expect(screen.getByRole("alert")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /^create$/i }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({
        no_dimension_access: true,
        no_measure_access: false,
        no_hierarchy_access: false,
        included_dimension_ids: [],
      }),
    );
  });

  it("renders existing personas in the table", () => {
    usePersonasMock.mockReturnValue({
      data: [
        {
          id: "p1",
          model_id: "model-1",
          slug: "finance",
          name: "Finance scope",
          description: "Finance analyst view",
          included_measure_ids: ["m1"],
          included_dimension_ids: [],
          included_hierarchy_ids: [],
          audience_roles: ["finance_analyst"],
          default_filters: {},
          bypass_row_security: false,
          includes_hidden_columns: false,
          created_at: "2026-04-24T00:00:00Z",
          updated_at: "2026-04-24T00:00:00Z",
        },
      ],
      isLoading: false,
    });

    renderPanel();

    expect(screen.getByText("Finance scope")).toBeInTheDocument();
    expect(screen.getByText("finance_analyst")).toBeInTheDocument();
  });

  it("requires confirmation before enabling bypass_row_security on save", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    createMock.mockResolvedValue({
      id: "new-id",
      model_id: "model-1",
      slug: "bypass_scope",
      name: "Bypass scope",
      description: null,
      included_measure_ids: [],
      included_dimension_ids: [],
      included_hierarchy_ids: [],
      audience_roles: [],
      default_filters: {},
      bypass_row_security: true,
      includes_hidden_columns: false,
      created_at: "2026-04-24T00:00:00Z",
      updated_at: "2026-04-24T00:00:00Z",
    });

    renderPanel();

    await user.click(screen.getByRole("button", { name: /new persona/i }));
    await user.type(screen.getByLabelText(/^name/i), "Bypass scope");
    await user.type(screen.getByLabelText(/^slug/i), "bypass_scope");
    await user.click(
      screen.getByLabelText(/skip all enabled row-security rules/i),
    );
    await user.click(screen.getByRole("button", { name: /^create$/i }));

    // Dialog must appear before the create call is made
    expect(
      await screen.findByText(/Bypass Row Security\?/i),
    ).toBeInTheDocument();
    expect(createMock).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: /confirm bypass/i }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({
        name: "Bypass scope",
        bypass_row_security: true,
      }),
    );
  });

  it("does not re-prompt when saving a persona that was already in bypass mode", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({
      data: [
        {
          id: "p1",
          model_id: "model-1",
          slug: "already_bypassed",
          name: "Already bypassed",
          description: null,
          included_measure_ids: [],
          included_dimension_ids: [],
          included_hierarchy_ids: [],
          audience_roles: [],
          default_filters: {},
          bypass_row_security: true,
          includes_hidden_columns: false,
          created_at: "2026-04-24T00:00:00Z",
          updated_at: "2026-04-24T00:00:00Z",
        },
      ],
      isLoading: false,
    });
    updateMock.mockResolvedValue({});

    renderPanel();

    await user.click(screen.getByRole("button", { name: /edit/i }));
    const desc = screen.getByLabelText(/description/i);
    await user.type(desc, "new note");
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    // No confirmation dialog appears — only the previously-visible Delete
    // destructive confirm-dialog could have been summoned, and we never
    // clicked delete. The update body still carries bypass=true.
    expect(updateMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      "p1",
      expect.objectContaining({ bypass_row_security: true }),
    );
  });
});

describe("L13-PERSONA-AT parameter-aware filter codec", () => {
  const catalog = [
    { name: "@code", param_type: "string" as const },
    { name: "@enabled", param_type: "boolean" as const },
    { name: "@count", param_type: "number" as const },
    { name: "@regions", param_type: "multi_value" as const },
    { name: "@period", param_type: "date_range" as const },
  ];

  it("preserves string tokens that look like numbers or booleans", () => {
    const rows = parseParameterFilterRows(
      JSON.stringify({ "@code": "001", "@enabled": true }),
      catalog,
    );
    expect(JSON.parse(serializeFilterRows(rows, catalog))).toEqual(
      { "@code": "001", "@enabled": true },
    );
  });

  it("round-trips arrays containing commas and complete date ranges", () => {
    const value = {
      "@regions": ["North, America", "EMEA"],
      "@period": { from: "2026-01-01", to: "2026-12-31" },
    };
    const rows = parseParameterFilterRows(JSON.stringify(value), catalog);
    expect(JSON.parse(serializeFilterRows(rows, catalog))).toEqual(value);
  });

  it("keeps unsupported multi-entry operator objects opaque", () => {
    const value = { "@code": { eq: "001", neq: "002" } };
    const rows = parseParameterFilterRows(JSON.stringify(value), catalog);
    expect(rows[0]).toMatchObject({ dim: "@code", op: "__raw" });
    expect(JSON.parse(serializeFilterRows(rows, catalog))).toEqual(value);
  });
});

describe("PersonasPanel — column restriction persistence (F-008-07)", () => {
  const TAG = {
    id: "tag-1",
    model_id: "model-1",
    tag_name: "PII",
    description: null,
    created_at: "2026-04-24T00:00:00Z",
    columns: [
      { column_id: "c1", table_name: "customers", column_name: "email" },
    ],
  };
  const PERSONA = {
    id: "p1",
    model_id: "model-1",
    slug: "partner",
    name: "Partner",
    description: null,
    included_measure_ids: [],
    included_dimension_ids: [],
    included_hierarchy_ids: [],
    audience_roles: [],
    default_filters: {},
    bypass_row_security: false,
    includes_hidden_columns: false,
    created_at: "2026-04-24T00:00:00Z",
    updated_at: "2026-04-24T00:00:00Z",
  };

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    usePersonasMock.mockReset();
    preflightMock.mockClear();
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    getRestrictionsMock.mockReset();
    setRestrictionsMock.mockReset();
    getRestrictionsMock.mockResolvedValue([]);
    setRestrictionsMock.mockResolvedValue([]);
    useMeasuresMock.mockReturnValue({ data: [], isLoading: false });
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    useHierarchiesMock.mockReturnValue({ data: [], isLoading: false });
    useDataTagsMock.mockReturnValue({ data: [TAG], isLoading: false });
    useParametersMock.mockReturnValue({ data: [], isLoading: false });
    // F-026-04: authoring controls now require an editor role.
    window.localStorage.setItem("user_role", "modeler");
  });

  afterEach(() => {
    act(() => { vi.runOnlyPendingTimers(); });
    cleanup();
    vi.useRealTimers();
    window.localStorage.removeItem("user_role");
  });

  it("lets a modeller inspect saved restrictions in read-only mode", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({
      data: [{
        ...PERSONA,
        slug: "technical",
        name: "Technical",
        can_enable_hidden_columns: true,
        default_filters: { region: "EMEA" },
      }],
      isLoading: false,
    });
    getRestrictionsMock.mockResolvedValue([{ tag_id: TAG.id }]);

    renderPanel({ readOnly: true });

    const policy = await screen.findByRole("checkbox", { name: /require a persona/i });
    expect(policy).toBeDisabled();
    await user.click(screen.getByRole("button", { name: /view persona details/i }));
    expect(await screen.findByDisplayValue("EMEA")).toBeDisabled();
    const tag = screen.getByRole("checkbox", { name: /PII/i });
    expect(tag).toBeChecked();
    expect(tag).toBeDisabled();
    expect(screen.queryByRole("button", { name: /new persona|^save$|delete/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /enable hidden-field access/i })).toBeNull();
    expect(preflightMock).not.toHaveBeenCalled();
  });

  it("restores hidden-field access and shows the saved setting when reopened", async () => {
    const user = userEvent.setup();
    const { usePersonas } = await vi.importActual<typeof import("../../api/hooks")>("../../api/hooks");
    usePersonasMock.mockImplementation(usePersonas);
    let technical = {
      ...PERSONA, id: "built-in", slug: "technical", name: "Technical", can_enable_hidden_columns: true,
    };
    listMock.mockImplementation(async () => [technical, PERSONA]);
    updateMock.mockImplementation(async (_project, _model, id, body) => {
      expect(id).toBe(technical.id);
      expect(body).toEqual({ includes_hidden_columns: true });
      technical = { ...technical, includes_hidden_columns: true, can_enable_hidden_columns: false };
      return technical;
    });
    const { unmount } = renderPanel();
    const action = { name: /enable hidden-field access/i };

    const editRow = async (label: string) => {
      const row = await screen.findByRole("row", { name: new RegExp(label) });
      await user.click(within(row).getByRole("button", { name: /edit/i }));
      await screen.findByDisplayValue(label);
    };

    await editRow("Partner");
    expect(screen.queryByRole("button", action)).toBeNull();
    await user.click(screen.getByRole("button", { name: /cancel/i }));
    await editRow("Technical");
    expect(updateMock).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", action));
    expect(await screen.findByText(/includes explicitly hidden fields/i)).toBeVisible();

    unmount();
    renderPanel();
    await editRow("Technical");
    expect(screen.getByText(/includes explicitly hidden fields/i)).toBeVisible();
    expect(screen.queryByRole("button", action)).toBeNull();
  });

  it("persists ticked restrictions atomically when creating a persona (Bug-7051)", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [], isLoading: false });
    createMock.mockResolvedValue({ ...PERSONA, id: "new-id" });

    renderPanel();

    await user.click(screen.getByRole("button", { name: /new persona/i }));
    await user.type(screen.getByLabelText(/^name/i), "Partner");
    await user.type(screen.getByLabelText(/^slug/i), "partner");
    await user.click(screen.getByRole("checkbox", { name: /PII/ }));
    await user.click(screen.getByRole("button", { name: /^create$/i }));

    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    // Bug-7051: restricted_tag_ids is sent in the single atomic payload,
    // NOT via a separate setPersonaRestrictions call.
    expect(createMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      expect.objectContaining({ restricted_tag_ids: ["tag-1"] }),
    );
    expect(setRestrictionsMock).not.toHaveBeenCalled();
  });

  it("surfaces a backend error when the atomic save fails on update (Bug-7051)", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [PERSONA], isLoading: false });
    // Bug-7051: the backend validates restricted_tag_ids atomically and
    // returns an error in the same response — no separate restriction call.
    updateMock.mockRejectedValue(new Error("Invalid tag IDs"));

    renderPanel();

    await user.click(screen.getByRole("button", { name: /edit/i }));
    await user.click(await screen.findByRole("checkbox", { name: /PII/ }));
    await user.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    expect(
      await screen.findByText(/Invalid tag IDs/i),
    ).toBeInTheDocument();
    expect(setRestrictionsMock).not.toHaveBeenCalled();
  });

  it("locks the restrictions section when loading current restrictions fails", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({ data: [PERSONA], isLoading: false });
    getRestrictionsMock.mockRejectedValue(new Error("boom"));
    updateMock.mockResolvedValue({});

    renderPanel();

    await user.click(screen.getByRole("button", { name: /edit/i }));
    expect(
      await screen.findByText(/could not load this persona's column restrictions/i),
    ).toBeInTheDocument();
    const checkbox = await screen.findByRole("checkbox", { name: /PII/ });
    expect(checkbox).toBeDisabled();

    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    // Bug-7051: when restrictions could not be loaded, the body must NOT
    // include restricted_tag_ids — otherwise the backend would silently
    // wipe the persona's column security.
    const updateBody = updateMock.mock.calls[0][3];
    expect(updateBody).not.toHaveProperty("restricted_tag_ids");
  });

  // Bug-9156: openEdit awaits the restrictions before filling the editor, so
  // a slower response for an earlier click must not overwrite the persona the
  // user opened last — saving would then write to the wrong persona.
  it("fills the editor with the persona opened last, whatever order the restrictions return in", async () => {
    const user = userEvent.setup();
    const personaB = { ...PERSONA, id: "p2", slug: "auditor", name: "Auditor" };
    usePersonasMock.mockReturnValue({ data: [PERSONA, personaB], isLoading: false });
    let releaseA: (value: unknown[]) => void = () => {};
    getRestrictionsMock.mockImplementation((_p: string, _m: string, personaId: string) =>
      personaId === "p1"
        ? new Promise<unknown[]>((resolve) => { releaseA = resolve; })
        : Promise.resolve([]),
    );
    updateMock.mockResolvedValue({});

    renderPanel();
    const editButtons = screen.getAllByRole("button", { name: /edit/i });
    await user.click(editButtons[0]);
    await user.click(editButtons[1]);
    expect(await screen.findByDisplayValue("Auditor")).toBeInTheDocument();

    await act(async () => { releaseA([]); });
    expect(screen.getByDisplayValue("Auditor")).toBeInTheDocument();
    expect(screen.queryByDisplayValue("Partner")).toBeNull();

    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    expect(updateMock.mock.calls[0][2]).toBe("p2");
  });
});

describe("PersonasPanel empty-audience warning (F-008-12)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    usePersonasMock.mockReset();
    useMeasuresMock.mockReset();
    useDimensionsMock.mockReset();
    useHierarchiesMock.mockReset();
    useDataTagsMock.mockReset();
    useParametersMock.mockReset();
    preflightMock.mockClear();
    updateMock.mockReset();
    getRestrictionsMock.mockReset();
    getRestrictionsMock.mockResolvedValue([]);
    useMeasuresMock.mockReturnValue({
      data: [{ id: "m1", name: "Revenue" }],
      isLoading: false,
    });
    useDimensionsMock.mockReturnValue({ data: [], isLoading: false });
    useHierarchiesMock.mockReturnValue({ data: [], isLoading: false });
    useDataTagsMock.mockReturnValue({ data: [], isLoading: false });
    useParametersMock.mockReturnValue({ data: [], isLoading: false });
    window.localStorage.setItem("user_role", "modeler");
  });

  afterEach(() => {
    act(() => { vi.runOnlyPendingTimers(); });
    cleanup();
    vi.useRealTimers();
    window.localStorage.removeItem("user_role");
  });

  it("warns when a narrowing persona has no audience role", async () => {
    const user = userEvent.setup();
    usePersonasMock.mockReturnValue({
      data: [{
        id: "p-sales",
        model_id: "model-1",
        slug: "sales",
        name: "Sales",
        description: null,
        included_measure_ids: ["m1"],
        included_dimension_ids: [],
        included_hierarchy_ids: [],
        audience_roles: [],
        default_filters: {},
        bypass_row_security: false,
        includes_hidden_columns: false,
        created_at: "2026-04-24T00:00:00Z",
        updated_at: "2026-04-24T00:00:00Z",
      }],
      isLoading: false,
    });

    renderPanel();
    await user.click(screen.getByRole("button", { name: /edit/i }));
    expect(
      await screen.findByText(/add at least one audience role/i),
    ).toBeInTheDocument();
  });

  it("saves exact text, typed ranges, and parameter overrides by identity", async () => {
    const user = userEvent.setup();
    const regionId = "ddd7d79d-ef62-4449-b74f-f4f96ba70fbe";
    const quantityId = "d2d92e40-a67b-4d86-901a-9d01dc01cccd";
    updateMock.mockResolvedValue({});
    usePersonasMock.mockReturnValue({
      data: [{
        id: "p-sales",
        model_id: "model-1",
        slug: "sales",
        name: "Sales",
        description: null,
        included_measure_ids: ["m1"],
        included_dimension_ids: [],
        included_hierarchy_ids: [],
        audience_roles: ["sales"],
        default_filters: {
          [quantityId]: { between: [10, 20] },
          "@period": { from: "2026-01-01", to: "2026-12-31" },
        },
        bypass_row_security: false,
        includes_hidden_columns: false,
        created_at: "2026-04-24T00:00:00Z",
        updated_at: "2026-04-24T00:00:00Z",
      }],
      isLoading: false,
    });
    useDimensionsMock.mockReturnValue({
      data: [
        { id: regionId, name: "region_code", display_name: "Region code" },
        { id: quantityId, name: "quantity", display_name: "Quantity" },
      ],
      isLoading: false,
    });

    useParametersMock.mockReturnValue({
      data: [
        { id: "period", name: "@period", param_type: "date_range" },
        { id: "limit", name: "@limit", param_type: "number" },
      ],
    });
    renderPanel();
    await user.click(screen.getByRole("button", { name: /edit/i }));
    await user.click(await screen.findByRole("button", { name: /add filter/i }));
    const [range, region] = screen.getAllByRole("textbox", { name: /^value/i });
    fireEvent.change(range, { target: { value: "[11," } });
    fireEvent.change(region, { target: { value: " 001 " } });
    const useJson = screen.getByLabelText(enMessages["personas.filterJsonValue"]);
    fireEvent.click(useJson);
    expect(region).toHaveValue('" 001 "');
    fireEvent.click(useJson);
    expect(region).toHaveValue(" 001 ");
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    expect(screen.getByText(enMessages["personas.errorStructuredFilterInvalid"])).toBeInTheDocument();
    expect(updateMock).not.toHaveBeenCalled();
    fireEvent.change(range, { target: { value: "[11, 25]" } });
    await user.click(screen.getByRole("button", { name: /add parameter override/i }));
    const values = screen.getAllByRole("textbox", { name: /^value/i });
    fireEvent.change(values[values.length - 1], { target: { value: "8" } });
    await user.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(updateMock).toHaveBeenCalledWith(
      "proj-1", "model-1", "p-sales", expect.objectContaining({
        default_filters: {
          [regionId]: " 001 ",
          [quantityId]: { between: [11, 25] },
          "@period": { from: "2026-01-01", to: "2026-12-31" },
          "@limit": 8,
        },
      }),
    ));
    expect(updateMock).toHaveBeenCalledTimes(1);
  });
  it("preserves a stored numeric restriction across other edits and history replay", async () => {
    const user = userEvent.setup();
    const { default: api, personasApi } = await vi.importActual<typeof import("../../api/client")>("../../api/client");
    const adapter = api.defaults.adapter;
    const writes: string[] = [];
    const history: CustomEvent[] = [];
    const capture = (event: Event) => history.push(event as CustomEvent);
    const raw = `{
      "id":"p-sales","slug":"sales","name":"Sales","description":null,
      "included_measure_ids":["m1"],"included_dimension_ids":[],"included_hierarchy_ids":[],
      "audience_roles":["sales"],"default_filters":{"account":9007199254740993,"@limit":10000000000000000,"@versions":[1.0],"@codes":[1],"@builds":[1e+16]}
    }`;
    api.defaults.adapter = async (config) => {
      if (config.method === "patch") writes.push(config.data);
      return { config, status: 200, statusText: "OK", headers: {},
        data: config.url?.endsWith("/personas") ? `[${raw}]` : raw };
    };
    window.addEventListener("canvas-history-action", capture);
    try {
      const ids = ["proj-1", "model-1", "p-sales"] as const;
      const data = await personasApi.list(ids[0], ids[1]);
      expect(String((await personasApi.get(...ids)).default_filters?.account)).toBe("9007199254740993");
      usePersonasMock.mockReturnValue({ data, isLoading: false });
      useDimensionsMock.mockReturnValue({ data: [{ id: "account", name: "Account" }] });
      useParametersMock.mockReturnValue({ data: [
        { id: "limit", name: "@limit", param_type: "number" },
        { id: "versions", name: "@versions", param_type: "multi_value" },
        { id: "codes", name: "@codes", param_type: "multi_value" },
        { id: "builds", name: "@builds", param_type: "multi_value" },
      ] });
      updateMock.mockImplementation(personasApi.update);
      renderPanel();
      await user.click(screen.getByRole("button", { name: /edit/i }));
      fireEvent.change(await screen.findByLabelText(/^description/i), { target: { value: "Top accounts" } });
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(1));
      expect(JSON.parse(writes[0]).description).toBe("Top accounts");
      expect(JSON.parse(writes[0])).not.toHaveProperty("default_filters");
      expect(history[0].detail.action.undo.data).not.toHaveProperty("default_filters");

      await user.click(await screen.findByRole("button", { name: /edit/i }));
      expect(await screen.findByDisplayValue("9007199254740993")).toBeInTheDocument();
      fireEvent.change(screen.getByDisplayValue("10000000000000000"), { target: { value: "8" } });
      expect((screen.getByLabelText(/advanced json/i) as HTMLTextAreaElement).value).toContain("9007199254740993");
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(2));
      const { undo, redo } = history[1].detail.action;
      await personasApi.update(...ids, undo.data);
      await personasApi.update(...ids, redo.data);
      expect(writes.slice(1).map((body) => JSON.parse(body).default_filters["@limit"])).toEqual([8, 1e16, 8]);
      for (const body of writes.slice(1)) {
        expect(body).toContain('"account":9007199254740993');
        expect(body).toContain('"@versions":[1.0]');
      }

      await user.click(await screen.findByRole("button", { name: /edit/i }));
      fireEvent.change(await screen.findByDisplayValue("9007199254740993"), {
        target: { value: "9007199254740995" },
      });
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(3));
      expect(writes[4]).toContain('"account":9007199254740995');
      await personasApi.update(...ids, history[2].detail.action.undo.data);
      await personasApi.update(...ids, history[2].detail.action.redo.data);
      expect(writes[5]).toContain('"account":9007199254740993');
      expect(writes[6]).toContain('"account":9007199254740995');

      // Changing only the spelling of a member is a change and is sent.
      await user.click(await screen.findByRole("button", { name: /edit/i }));
      expect(await screen.findByDisplayValue("[1e+16]")).toBeInTheDocument();
      fireEvent.change(screen.getByDisplayValue("[1]"), { target: { value: "[1.0]" } });
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(4));
      expect(writes[7]).toContain('"@codes":[1.0]');
      await personasApi.update(...ids, history[3].detail.action.undo.data);
      await personasApi.update(...ids, history[3].detail.action.redo.data);
      expect(writes[8]).toContain('"@codes":[1]');
      expect(writes[9]).toContain('"@codes":[1.0]');

      await user.click(await screen.findByRole("button", { name: /edit/i }));
      fireEvent.change(await screen.findByDisplayValue("[1]"), { target: { value: "[1e16]" } });
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(5));
      expect(writes[10]).toContain('"@codes":[1e16]');
      await personasApi.update(...ids, history[4].detail.action.redo.data);
      expect(writes[11]).toContain('"@builds":[1e+16]');

      await user.click(await screen.findByRole("button", { name: /edit/i }));
      fireEvent.change(await screen.findByLabelText(/advanced json/i), { target: {
        value: '{"account": 9007199254740995, "@limit": 8, "@versions": [1.0], "@codes": [2.0, 1e3], "@builds": [1e16]}',
      } });
      await user.click(screen.getByRole("button", { name: /^save$/i }));
      await waitFor(() => expect(history).toHaveLength(6));
      expect(writes[12]).toContain('"@versions":[1.0],"@codes":[2.0,1e3],"@builds":[1e16]');
    } finally {
      api.defaults.adapter = adapter;
      window.removeEventListener("canvas-history-action", capture);
    }
  });
});

describe("dimension filter list values", () => {
  it.each(["in", "not_in"])("preserves the members and operator for %s", (op) => {
    const values = ["North, America", "001", "true", "", null];
    const saved = JSON.parse(serializeFilterRows([{ dim: "region-id", op, value: JSON.stringify(values) }]));
    expect(saved).toEqual({ "region-id": op === "in" ? values : { not_in: values } });
  });
});

it.each([
  { shape: "array", operand: ["EMEA", "APAC"] },
  { shape: "object", operand: { in: ["EMEA", "APAC"] } },
])("keeps equality when its JSON operand is an $shape", ({ operand }) => {
  const saved = JSON.parse(serializeFilterRows([
    { dim: "region-id", op: "eq", value: JSON.stringify(operand), json: true },
  ]));
  expect(saved).toEqual({ "region-id": { eq: operand } });
});

it("distinguishes text codes from integer list, range and comparison operands", () => {
  const row = { dim: "region-id", op: "eq", value: "9007199254740993" };
  expect(JSON.parse(serializeFilterRows([row]))).toEqual({ "region-id": row.value });
  const members = "[9007199254740993,7]";
  const range = "[9007199254740993,9007199254740995]";
  const saved = serializeFilterRows([
    { dim: "accounts", op: "in", value: members },
    { dim: "bounds", op: "between", value: range },
    { dim: "other", op: "gt", value: "-9007199254740993", json: true },
  ]);
  expect(saved.replace(/\s/g, "")).toBe(
    `{"accounts":${members},"bounds":{"between":${range}},"other":{"gt":-9007199254740993}}`,
  );
});

it("saves equivalent number spellings and refuses numbers that would change on the wire", () => {
  const catalog = [{ name: "@limit", param_type: "number" as const }];
  const exact = { dim: "@limit", op: "eq", value: "10000000000000000" };
  expect(serializeFilterRows([exact], catalog)).toContain("10000000000000000");
  expect(JSON.parse(serializeFilterRows([exact], catalog))).toEqual({ "@limit": 1e16 });
  for (const value of ["9007199254740993", "1000000000000000128", "1000000000000000000000"]) {
    expect(serializeFilterRows([{ ...exact, value }], catalog)).toContain(`"@limit": ${value}`);
  }
  const list = serializeFilterRows([{ ...exact, value: '[7,"9007199254740993",9007199254740993]' }],
    [{ name: "@limit", param_type: "multi_value" }]);
  expect(list.replace(/\s/g, "")).toBe('{"@limit":[7,"9007199254740993",9007199254740993]}');
  for (const value of ["9007199254740993.0", "1e-324", "1e309", "1".repeat(310)]) {
    expect(() => serializeFilterRows([{ ...exact, value }], catalog)).toThrow();
  }
  const range = { dim: "region-id", op: "between", value: "[-0.0310, 1e16]", json: true };
  expect(JSON.parse(serializeFilterRows([range])))
    .toEqual({ "region-id": { between: [-0.031, 1e16] } });
  expect(() => serializeFilterRows([{ ...range, value: "[0, 9007199254740993e0]" }])).toThrow();
});
