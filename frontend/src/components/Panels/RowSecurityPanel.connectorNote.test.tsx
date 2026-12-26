import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import en, { I18nContext, loadLocale } from "../../i18n";
import { ConfirmProvider } from "../Confirm";

/**
 * Bug-8904 — the simulate response carries `connector_note`, a warning that the
 * server could NOT resolve the model's connector definitively and compiled the
 * previewed predicate with a fallback dialect. The preview may therefore quote
 * identifiers differently from the connector that actually runs the query.
 *
 * The field reached the browser and died there: nothing rendered it, so a
 * modeller read a possibly-wrong predicate as authoritative. These tests assert
 * the warning text comes from the SERVER PAYLOAD — not from an i18n constant —
 * and that a definitive resolution stays quiet.
 */
const simulateMock = vi.fn();
const deleteMock = vi.fn();
const updateMock = vi.fn();

vi.mock("../../api/client", () => ({
  authApi: { me: vi.fn(async () => ({ id: "author" })) },
  modelsApi: { get: vi.fn(async (_p: string, id: string) => ({ id, deployed_version_id: "v1" })) },
  personasApi: { list: vi.fn(async () => []) },
  factGroupsApi: { list: vi.fn(async () => []) },
  fieldCompatibilityApi: { surface: vi.fn(async () => { throw new Error("No scoped fixture requested"); }) },

  rowSecurityApi: {
    simulate: (...args: unknown[]) => simulateMock(...args),
    create: vi.fn(),
    update: (...args: unknown[]) => updateMock(...args),
    delete: (...args: unknown[]) => deleteMock(...args),
  },
}));

const hooksState = vi.hoisted(() => ({
  rules: [] as Array<Record<string, unknown>>,
  rulesLoadFailed: false,
  retryRules: vi.fn(),
  contextKey: "model-1",
}));

vi.mock("../../api/hooks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/hooks")>(),
  useRowSecurityRules: () => ({
    data: hooksState.rules,
    isLoading: false,
    isError: hooksState.rulesLoadFailed,
    refetch: hooksState.retryRules,
  }),
  useDimensions: () => ({
    data: [{ id: "north-region", name: "north.region", display_name: "Region" }],
    isLoading: false,
  }),
  useSources: () => ({ data: [], isLoading: false }),
  useAllModelTables: () => ({ data: [], isLoading: false }),
  useModel: () => ({ data: { slug: "modely" }, isLoading: false }),
  useTargetAvailability: () => ({ contextKey: hooksState.contextKey, scoped: false, assertCurrent: () => {} }),
}));


import RowSecurityPanel from "./RowSecurityPanel";

const SERVER_NOTE =
  "The protected dimensions in this model span more than one source connector " +
  "(bigquery, postgresql). The preview below was compiled for postgresql — the " +
  "model's primary source — so identifier quoting may differ from the connector " +
  "that actually runs the query.";

function baseResult(extra: Record<string, unknown> = {}) {
  return {
    user_identity: "alice@example.com",
    roles: ["manager"],
    active_rule_ids: ["r1"],
    compiled_predicate: '"region" = \'FR\'',
    ...extra,
  };
}

let switchModelContext: () => void = () => {};

function ModelContextNavigator() {
  const navigate = useNavigate();
  switchModelContext = () => {
    hooksState.contextKey = "model-2";
    navigate("/p/proj-1/m/model-2");
  };
  return null;
}

function renderPanel(messages: Record<string, string> = en) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={messages}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/p/proj-1/m/model-1"]}>
            <ModelContextNavigator />
            <Routes>
              <Route path="/p/:projectId/m/:modelId" element={<RowSecurityPanel readOnly={false} />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

async function runSimulate(user: ReturnType<typeof userEvent.setup>, probe = false) {
  await user.click(screen.getByRole("button", { name: /simulate as user/i }));
  const dialog = await screen.findByRole("dialog");
  await user.type(
    within(dialog).getByLabelText(/user identity/i),
    "alice@example.com",
  );
  await user.click(within(dialog).getByRole("button", { name: probe ? /run governed probe/i : /preview/i }));
  return dialog;
}

describe("RowSecurityPanel connector_note (Bug-8904)", () => {
  beforeEach(() => {
    simulateMock.mockReset();
    deleteMock.mockReset();
    updateMock.mockReset();
    hooksState.rules = [];
    hooksState.rulesLoadFailed = false;
    hooksState.retryRules.mockReset();
    hooksState.contextKey = "model-1";
    switchModelContext = () => {};
    localStorage.setItem("user_role", "modeler");
  });

  afterEach(() => localStorage.removeItem("user_role"));

  it("offers a retry when row-security rules could not be loaded", async () => {
    hooksState.rulesLoadFailed = true;
    renderPanel();

    const alert = screen.getByText(/row-security rules could not be loaded/i).closest('[role="alert"]')!;
    expect(screen.queryByText(/no row security rules defined/i)).toBeNull();
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(hooksState.retryRules).toHaveBeenCalledOnce();
  });

  it("keeps the rule visible and reports a failed delete", async () => {
    hooksState.rules = [{
      id: "north",
      name: "North sales",
      rule_type: "role_predicate",
      attribute_source: "jwt_role",
      dimension_path: "north.region",
      is_enabled: true,
    }];
    deleteMock.mockRejectedValue(new Error("Deletion was refused"));
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete rule" }));
    expect(await screen.findByText("Deletion was refused")).toBeVisible();
    expect(screen.getByText("North sales")).toBeVisible();
  });

  it("lets a modeller disable a rule using its labelled control", async () => {
    const rule = {
      id: "north",
      name: "North sales",
      rule_type: "role_predicate",
      dimension_path: "north.region",
      predicate_expression: "dimension_equals('north.region', 'NORTH')",
      attribute_source: "jwt_role",
      applies_to_roles: ["member"],
      is_enabled: true,
    };
    hooksState.rules = [rule];
    updateMock.mockResolvedValue({ ...rule, is_enabled: false });
    renderPanel();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("checkbox", { name: "Enabled" }));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(updateMock).toHaveBeenCalledWith(
      "proj-1", "model-1", "north", expect.objectContaining({ is_enabled: false }),
    );
  });

  it("suppresses an old simulation error after switching model context", async () => {
    let rejectA!: (error: Error) => void;
    simulateMock.mockImplementation(() => new Promise((_resolve, reject) => { rejectA = reject; }));
    renderPanel();
    const user = userEvent.setup();
    const dialog = await runSimulate(user);
    await act(async () => { switchModelContext(); });
    rejectA(new Error("stale model A failure"));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: /preview/i })).toBeEnabled());
    expect(screen.queryByText("stale model A failure")).toBeNull();
  });

  it("discards a preview that arrives after the modeller closes and reopens the dialog", async () => {
    let resolvePreview!: (result: ReturnType<typeof baseResult>) => void;
    simulateMock.mockImplementation(() => new Promise((resolve) => { resolvePreview = resolve; }));
    renderPanel();
    const user = userEvent.setup();
    const dialog = await runSimulate(user);
    await user.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(screen.getByRole("button", { name: /simulate as user/i }));

    await act(async () => { resolvePreview(baseResult({ compiled_predicate: "previous preview" })); });
    expect(screen.queryByText("previous preview")).toBeNull();
  });

  it("renders the server's connector warning verbatim", async () => {
    simulateMock.mockResolvedValue(baseResult({ connector_note: SERVER_NOTE }));
    renderPanel();
    const user = userEvent.setup();

    await runSimulate(user);

    await waitFor(() => expect(simulateMock).toHaveBeenCalled());
    expect(simulateMock.mock.calls[0][2]).toMatchObject({ preview_scope: "model" });
    // The exact server string, so a future refactor cannot silently swap it for
    // a static i18n sentence that no longer reflects what the server decided.
    expect(await screen.findByText(SERVER_NOTE)).toBeTruthy();
  });

  it("shows no warning when the server resolved the connector definitively", async () => {
    simulateMock.mockResolvedValue(baseResult({ connector_note: null }));
    renderPanel();
    const user = userEvent.setup();

    await runSimulate(user);

    await waitFor(() => expect(simulateMock).toHaveBeenCalled());
    // The predicate still renders...
    expect(await screen.findByText('"region" = \'FR\'')).toBeTruthy();
    // ...but nothing warns about dialect quoting.
    expect(screen.queryByText(/identifier quoting may differ/i)).toBeNull();
  });

  it("states OR-of-named-grants composition and fail-closed limits (F-007-04 / F-007-10)", () => {
    renderPanel();
    expect(screen.getByText(/Named role grants OR together/i)).toBeInTheDocument();
    expect(screen.getByText(/Unsupported query shapes are refused/i)).toBeInTheDocument();
  });

  it("i18n-qualifies the attribute-source chip (F-007-12 / Bug-8191)", () => {
    hooksState.rules = [
      {
        id: "r-claim",
        name: "dept claim",
        is_enabled: true,
        rule_type: "role_predicate",
        predicate_expression: "in('department', USER)",
        applies_to_roles: ["analyst"],
        attribute_source: "saml_claim",
        attribute_claim_name: "department",
      },
    ];
    renderPanel();
    expect(screen.getByText("via SAML claim:department")).toBeInTheDocument();
    expect(screen.queryByText(/saml_claim/)).toBeNull();
  });

  it("lets a modeller preview policy and distinguishes an absent predicate from a denied subject", async () => {
    const user = userEvent.setup();
    simulateMock.mockResolvedValue(
      baseResult({ compiled_predicate: null, active_rule_ids: [] }),
    );
    renderPanel();
    const dialog = await runSimulate(user);
    expect(within(dialog).queryByRole("button", { name: /run governed probe/i })).toBeNull();
    expect(within(dialog).queryByLabelText(/probe query/i)).toBeNull();
    expect(
      await screen.findByText(/no row-security predicate applies in this model-wide preview/i),
    ).toBeTruthy();

    simulateMock.mockResolvedValue(
      baseResult({
        compiled_predicate: "FALSE",
        active_rule_ids: [],
        applied_rules: [{ rule_id: "__deny_all__" }],
      }),
    );
    await user.click(screen.getByRole("button", { name: /preview/i }));
    expect(await screen.findByText(/Deny-all:/i)).toBeTruthy();
    expect(screen.queryByText(/greyed-out/i)).toBeNull();
    await user.type(within(dialog).getByLabelText(/user identity/i), "2");
    expect(screen.queryByText(/Deny-all:/i)).toBeNull();
  });

  it("shows one compiled string, not a per-rule fire tree (G-007-03)", async () => {
    const user = userEvent.setup();
    simulateMock.mockResolvedValue(baseResult());
    renderPanel();
    await runSimulate(user);
    expect(await screen.findByText('"region" = \'FR\'')).toBeTruthy();
    expect(screen.queryByText(/greyed-out/i)).toBeNull();
    expect(screen.queryByText(/fire \/ not-fire/i)).toBeNull();
  });

  it("renders probe rows when simulate executed (F-007-03 / G-007-01)", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    simulateMock.mockResolvedValue(baseResult({
      executed: true,
      route_type: "source",
      columns: ["region", "cnt"],
      rows: [["FR", 12]],
      row_count: 1,
    }));
    renderPanel();
    const user = userEvent.setup();
    await runSimulate(user, true);
    expect(simulateMock.mock.calls[0][2].probe_query).toMatch(/GROUP BY/i);
    expect(await screen.findByText("FR")).toBeTruthy();
    expect(screen.getByText("12")).toBeTruthy();
  });

  it("displays translated attribute-source labels on saved rules and simulation guidance while preserving API payloads", async () => {
    hooksState.rules = [
      {
        id: "r-group",
        name: "Finance group",
        rule_type: "role_predicate",
        attribute_source: "idp_group",
        dimension_path: "north.region",
        predicate_expression: "dimension_equals('region', 'EMEA')",
        applies_to_roles: ["finance-eu"],
        is_enabled: true,
      },
      {
        id: "r-saml",
        name: "SAML dept",
        rule_type: "role_predicate",
        attribute_source: "saml_claim",
        attribute_claim_name: "department",
        dimension_path: "north.region",
        predicate_expression: "dimension_equals('region', 'NA')",
        applies_to_roles: ["sales"],
        is_enabled: true,
      },
      {
        id: "r-oidc",
        name: "OIDC scope",
        rule_type: "role_predicate",
        attribute_source: "oidc_scope",
        attribute_claim_name: "scope",
        dimension_path: "north.region",
        predicate_expression: "dimension_equals('region', 'APAC')",
        applies_to_roles: ["reports:read"],
        is_enabled: true,
      },
    ];
    simulateMock.mockResolvedValue(baseResult());
    renderPanel();
    const user = userEvent.setup();

    expect(screen.getByText("via IdP group")).toBeInTheDocument();
    expect(screen.getByText("via SAML claim:department")).toBeInTheDocument();
    expect(screen.getByText("via OIDC scope:scope")).toBeInTheDocument();
    expect(screen.queryByText(/idp_group|saml_claim|oidc_scope/)).toBeNull();

    await user.click(screen.getByRole("button", { name: /simulate as user/i }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Used to test IdP group rules/i)).toBeInTheDocument();
    expect(within(dialog).queryByText(/idp_group/)).toBeNull();

    await user.type(within(dialog).getByLabelText(/user identity/i), "alice@example.com");
    await user.type(within(dialog).getByLabelText(/^Groups$/i), "finance-eu");
    await user.type(within(dialog).getByLabelText(/^Claims$/i), "department=sales{enter}scope=reports:read");
    await user.click(within(dialog).getByRole("button", { name: /preview/i }));

    await waitFor(() =>
      expect(simulateMock).toHaveBeenCalledWith(
        "proj-1",
        "model-1",
        expect.objectContaining({
          groups: ["finance-eu"],
          claims: { department: "sales", scope: "reports:read" },
        }),
      ),
    );
  });

  it.each(["de", "fr", "ar", "es", "ja", "pt", "zh"])(
    "renders readable localized row-security guidance without internal identifiers in %s while preserving canonical payloads",
    async (locale) => {
      const messages = await loadLocale(locale);
      hooksState.rules = [
        {
          id: "r-group",
          name: "Finance group",
          rule_type: "role_predicate",
          attribute_source: "idp_group",
          dimension_path: "north.region",
          predicate_expression: "dimension_equals('region', 'EMEA')",
          applies_to_roles: ["finance-eu"],
          is_enabled: true,
        },
      ];
      simulateMock.mockResolvedValue(baseResult());
      renderPanel(messages);
      const user = userEvent.setup();

      const label = (key: string) => messages[key] ?? en[key];
      expect(screen.getByText(label("rowSecurity.limitationsAlert"))).toBeInTheDocument();
      expect(screen.queryByText(/row_security_unsupported_shape/)).toBeNull();
      expect(screen.queryByText(/idp_group/)).toBeNull();

      await user.click(screen.getByRole("button", { name: label("rowSecurity.simulateAsUser") }));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText(label("rowSecurity.simGroupsHelperText"))).toBeInTheDocument();
      expect(within(dialog).queryByText(/idp_group/)).toBeNull();

      await user.type(within(dialog).getByLabelText(label("rowSecurity.userIdentityLabel")), "alice@example.com");
      await user.type(within(dialog).getByLabelText(label("rowSecurity.simGroupsLabel")), "finance-eu");
      await user.type(within(dialog).getByLabelText(label("rowSecurity.simClaimsLabel")), "department=sales");
      await user.click(within(dialog).getByRole("button", { name: label("rowSecurity.previewModelPolicies") }));

      await waitFor(() =>
        expect(simulateMock).toHaveBeenCalledWith(
          "proj-1",
          "model-1",
          expect.objectContaining({
            groups: ["finance-eu"],
            claims: { department: "sales" },
          }),
        ),
      );
    },
  );
});
