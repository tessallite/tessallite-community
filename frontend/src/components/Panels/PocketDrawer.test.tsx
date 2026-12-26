/**
 * Bug-8162 — the pocket drawer must tell "your SQL is wrong" apart from
 * "we could not check your SQL".
 *
 * The backend now answers 503 when the query-router cannot be reached, instead
 * of collapsing an outage into the same 400/422/`ok=false` a real rejection
 * uses. That distinction is only useful if the UI preserves it: rendering the
 * server's diagnostic prose for a 503 would tell a modeller with correct SQL
 * that their SQL failed validation.
 */
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import en from "../../i18n";

// The create flow tests below render the drawer; keep its data layer fake.
vi.mock("../../api/client", () => ({
  modelSettingsApi: { list: vi.fn(() => Promise.resolve({ items: [] })) },
  pocketsApi: {
    create: vi.fn(),
    refresh: vi.fn(),
    listRuns: vi.fn(() => Promise.resolve([])),
    validate: vi.fn(() => Promise.resolve({ok: true, stage: "probe"})),
    dryRun: vi.fn(() => Promise.resolve({ok: true, row_count: 2})),
    getPolicy: vi.fn(() => Promise.resolve(null)),
    updateCompound: vi.fn(),
  },
}));
vi.mock("../../api/hooks", () => ({
  useFactGroups: vi.fn(() => ({data: [{id: "sales", name: "Sales"}], isLoading: false, isError: false})),
  useModel: vi.fn(() => ({ data: { target_id: "target-1" } })),
  useTargets: vi.fn(() => ({ data: [{ id: "other" }, { id: "target-1" }, { id: "target-2" }] })),
}));
vi.mock("../Builder/emitDrawerHistory", () => ({
  recordCreate: vi.fn(),
  recordUpdate: vi.fn(),
}));
import { extractErrorAndViolations } from "./PocketDrawer";

const t = (key: string): string => (en as Record<string, string>)[key] ?? key;

it("shows why a pocket needs rebuilding and keeps its validated SQL read-only", async () => {
  const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
  const { I18nContext } = await import("../../i18n");
  const { ConfirmProvider } = await import("../Confirm");
  const { default: PocketDrawer } = await import("./PocketDrawer");
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const pocket = {
    id: "orders",
    target_id: "target-1",
    defining_sql: "SELECT * FROM sales",
    refresh_policy: "manual",
    status: "stale",
    invalidation_reason: "The target moved to another dataset.",
  };
  render(
    <QueryClientProvider client={qc}>
      <I18nContext.Provider value={en}>
        <ConfirmProvider>
          <PocketDrawer
            open mode="edit" projectId="project-1" modelId="model-1"
            pocket={pocket as never} onClose={() => {}}
          />
        </ConfirmProvider>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Rebuild required: The target moved to another dataset."))
    .toBeInTheDocument();
  expect(screen.getByRole("textbox")).toHaveAttribute("readonly");
  expect(screen.queryByText(/Validation failed:/)).not.toBeInTheDocument();
});

describe("PocketDrawer error mapping (Bug-8162)", () => {
  it("reports a 503 as 'could not be checked, retry', never as a verdict", () => {
    const { message, violations } = extractErrorAndViolations(
      {
        response: {
          status: 503,
          data: {
            detail:
              "validator_unavailable: the query validator could not be reached ...",
          },
        },
      },
      t,
    );
    expect(message).toBe(t("errors.validatorUnavailable"));
    expect(message).toContain("could not be reached");
    expect(message).toContain("has not been rejected");
    // The raw server diagnostic must not reach the user.
    expect(message).not.toContain("validator_unavailable:");
    expect(violations).toBeNull();
  });

  it("still reports a real rejection as a verdict on the SQL", () => {
    // The other half: an implementation that answered "retry" to every failure
    // would pass the test above and fail this one.
    const { message } = extractErrorAndViolations(
      {
        response: {
          status: 400,
          data: { detail: "column no_such_col does not exist" },
        },
      },
      t,
    );
    expect(message).toBe("column no_such_col does not exist");
    expect(message).not.toContain("could not be reached");
  });

  it("still surfaces structured subset violations unchanged", () => {
    const { message, violations } = extractErrorAndViolations(
      {
        response: {
          status: 400,
          data: {
            detail: {
              message: "Pocket SQL is not a valid model subset.",
              violations: [{ code: "not_select_star", message: "must SELECT *" }],
            },
          },
        },
      },
      t,
    );
    expect(message).toBe("Pocket SQL is not a valid model subset.");
    expect(violations).toHaveLength(1);
  });
});

// Bug-8113 / Bug-11204: a new pocket's first refresh starts with the create;
// A refusal tells the caller so the list can explain the failure and offer a retry.
describe("PocketDrawer create starts the first refresh", () => {
  const POCKET = { id: "pocket-new" };

  async function renderDrawer(
    refresh: ReturnType<typeof vi.fn>,
    onFirstRefreshNotStarted: (id: string, message: string) => void,
    factGroupId?: string,
  ) {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.create).mockResolvedValue(POCKET as never);
    vi.mocked(pocketsApi.refresh).mockImplementation(refresh);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <PocketDrawer
              open
              mode="create"
              projectId="project-1"
              modelId="model-1"
              prefillSql="SELECT 1"
              prefillFactGroupId={factGroupId}
              onClose={() => {}}
              onFirstRefreshNotStarted={onFirstRefreshNotStarted}
            />
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>,
    );
    const save = await screen.findByRole("button", { name: en["common.save"] });
    await waitFor(() => expect(save).not.toBeDisabled());
    save.click();
    return { pocketsApi };
  }

  it("starts the first refresh after create", async () => {
    const { modelSettingsApi } = await import("../../api/client");
    vi.mocked(modelSettingsApi.list).mockResolvedValueOnce({ items: [
      { key: "pocket.target_id", effective_value: "target-2" },
    ] } as never);
    const onNotStarted = vi.fn();
    const refresh = vi.fn().mockResolvedValue({ status: "queued" });
    const { pocketsApi } = await renderDrawer(refresh, onNotStarted, "sales");
    await waitFor(() => expect(pocketsApi.create).toHaveBeenCalled());
    expect(pocketsApi.create).toHaveBeenCalledWith("project-1", "model-1",
      expect.objectContaining({ target_id: "target-2", fact_group_id: "sales" }));
    await waitFor(() =>
      expect(refresh).toHaveBeenCalledWith("project-1", "model-1", "pocket-new"),
    );
    await waitFor(() => expect(onNotStarted).not.toHaveBeenCalled());
    // Bug-13031: a suggestion's group survives validation, sizing and save.
    fireEvent.click(screen.getByRole("button", {name: en["sqlEditor.validateButton"]}));
    await waitFor(() => expect(pocketsApi.validate).toHaveBeenCalledWith("project-1", "model-1",
      expect.objectContaining({fact_group_id: "sales"})));
    fireEvent.click(screen.getByRole("button", {name: en["sqlEditor.dryRunButton"]}));
    await waitFor(() => expect(pocketsApi.dryRun).toHaveBeenCalledWith("project-1", "model-1",
      expect.objectContaining({fact_group_id: "sales"})));
  });

  it.each([409, 500])("reports a first refresh refused with status %s", async (status) => {
    const onNotStarted = vi.fn();
    const refresh = vi.fn().mockRejectedValue({
      response: { status, data: { detail: "This pocket cannot be rebuilt" } },
    });
    const { pocketsApi } = await renderDrawer(refresh, onNotStarted);
    expect(pocketsApi.create).toHaveBeenCalledWith("project-1", "model-1",
      expect.objectContaining({ target_id: "target-1" }));
    await waitFor(() => expect(onNotStarted).toHaveBeenCalledWith("pocket-new", "This pocket cannot be rebuilt"));
  });
});

// Bug-9156: the drawer stays mounted between opens, so the schedule of the last
// edited pocket must not leak into a New pocket's create request.
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

describe("PocketDrawer schedule belongs to the pocket being opened", () => {
  it("uses the fresh policy after a cached stale policy and preserves it on a definition-only save", async () => {
    const user = userEvent.setup();
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.updateCompound).mockResolvedValue(undefined as never);
    const fresh = deferred<{ cron_expression: string; is_enabled: boolean }>();
    vi.mocked(pocketsApi.getPolicy).mockReturnValue(fresh.promise as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["pocket-policy", "project-1", "model-1", "pocket-a"], {
      cron_expression: "0 2 * * *", is_enabled: true,
    });
    const pocket = { id: "pocket-a", target_id: "target-1", defining_sql: "SELECT * FROM a", refresh_policy: "schedule", status: "failed" };
    const ui = () => (
      <QueryClientProvider client={qc}><I18nContext.Provider value={en}><ConfirmProvider>
        <PocketDrawer open mode="edit" projectId="project-1" modelId="model-1" pocket={pocket as never} onClose={() => {}} />
      </ConfirmProvider></I18nContext.Provider></QueryClientProvider>
    );
    const view = render(ui());
    await waitFor(() => expect(pocketsApi.getPolicy).toHaveBeenCalled());
    const save = screen.getByRole("button", { name: en["common.save"] });
    expect(save).toBeDisabled();
    fresh.resolve({ cron_expression: "0 5 * * *", is_enabled: false });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(screen.getByRole("tab", { name: en["pocketTables.drawer.tabSchedule"] }));
    expect(await screen.findByTestId("frequency-picker-select")).toHaveTextContent(en["frequency.daily5am"]);
    expect(screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] })).not.toBeChecked();
    await user.click(screen.getByRole("tab", { name: en["pocketTables.drawer.tabQuery"] }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "SELECT * FROM a WHERE active = true" } });
    await user.click(save);
    await waitFor(() => expect(pocketsApi.updateCompound).toHaveBeenCalledWith(
      "project-1", "model-1", "pocket-a", {
        definition: { defining_sql: "SELECT * FROM a WHERE active = true" },
        policy: { cron_expression: "0 5 * * *", is_enabled: false },
      },
    ));
    view.unmount();
    qc.clear();
  });

  it("blocks saving on policy failure and recovers through localized retry", async () => {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext, loadLocale } = await import("../../i18n");
    const messages = { ...en, ...await loadLocale("fr") };
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.updateCompound).mockClear();
    vi.mocked(pocketsApi.getPolicy).mockClear();
    const pending = deferred<{ cron_expression: string; is_enabled: boolean }>();
    vi.mocked(pocketsApi.getPolicy).mockReturnValue(pending.promise as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const pocket = { id: "pocket-b", target_id: "target-1", defining_sql: "SELECT * FROM b", refresh_policy: "schedule", status: "failed" };
    const view = render(<QueryClientProvider client={qc}><I18nContext.Provider value={messages}><ConfirmProvider>
      <PocketDrawer open mode="edit" projectId="project-1" modelId="model-1" pocket={pocket as never} onClose={() => {}} />
    </ConfirmProvider></I18nContext.Provider></QueryClientProvider>);
    await waitFor(() => expect(pocketsApi.getPolicy).toHaveBeenCalled());
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "SELECT * FROM b WHERE active = true" } });
    const save = screen.getByRole("button", { name: messages["common.save"] });
    expect(save).toBeDisabled();
    pending.reject(new Error("offline"));
    expect(await screen.findByText(messages["pocketTables.drawer.policyLoadFailed"])).toBeInTheDocument();
    expect(save).toBeDisabled();
    expect(pocketsApi.updateCompound).not.toHaveBeenCalled();
    vi.mocked(pocketsApi.getPolicy).mockResolvedValue({ cron_expression: "0 5 * * *", is_enabled: true } as never);
    fireEvent.click(screen.getByRole("button", { name: messages["common.retry"] }));
    await waitFor(() => expect(save).toBeEnabled());
    expect(screen.queryByText(messages["pocketTables.drawer.policyLoadFailed"])).not.toBeInTheDocument();
    view.unmount();
    qc.clear();
  });
  it("creates a new pocket with the default schedule after editing another", async () => {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.create).mockReset().mockResolvedValue({ id: "pocket-new" } as never);
    vi.mocked(pocketsApi.refresh).mockResolvedValue(undefined as never);
    vi.mocked(pocketsApi.getPolicy).mockResolvedValue({ cron_expression: "0 5 * * *", is_enabled: false } as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const pocketA = {
      id: "pocket-a", target_id: "target-1", defining_sql: "SELECT * FROM a",
      refresh_policy: "schedule", incremental_column: null, incremental_lookback_hours: null,
    };
    const ui = (open: boolean, mode: "create" | "edit") => (
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <PocketDrawer
              open={open}
              mode={mode}
              projectId="project-1"
              modelId="model-1"
              pocket={mode === "edit" ? (pocketA as never) : null}
              prefillSql={mode === "create" ? "SELECT 1" : undefined}
              onClose={() => {}}
            />
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>
    );
    const view = render(ui(true, "edit"));
    await waitFor(() => expect(pocketsApi.getPolicy).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 50));

    view.rerender(ui(false, "create"));
    view.rerender(ui(true, "create"));
    const save = await screen.findByRole("button", { name: en["common.save"] });
    await waitFor(() => expect(save).not.toBeDisabled());
    save.click();

    await waitFor(() => expect(pocketsApi.create).toHaveBeenCalled());
    const payload = vi.mocked(pocketsApi.create).mock.calls[0][2] as { refresh_cron: string | null; refresh_policy_enabled: boolean };
    expect(payload.refresh_cron).toBe("0 2 * * *");
    expect(payload.refresh_policy_enabled).toBe(true);
  });

  it("preserves the loaded policy and SQL edit across target and pocket refetches", async () => {
    const user = userEvent.setup();
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    const { useTargets } = await import("../../api/hooks");
    vi.mocked(pocketsApi.getPolicy).mockResolvedValue({
      cron_expression: "0 3 * * *",
      is_enabled: false,
    } as never);
    vi.mocked(pocketsApi.updateCompound).mockResolvedValue(undefined as never);
    let targets = [{ id: "target-1" }];
    vi.mocked(useTargets).mockImplementation(() => ({ data: targets }) as never);
    let pocket = {
      id: "pocket-a", target_id: "target-1", defining_sql: "SELECT * FROM a",
      refresh_policy: "schedule", incremental_column: null, incremental_lookback_hours: null,
      status: "failed",
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ui = () => (
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <PocketDrawer
              open
              mode="edit"
              projectId="project-1"
              modelId="model-1"
              pocket={pocket as never}
              onClose={() => {}}
            />
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>
    );
    const view = render(ui());
    await waitFor(() => expect(pocketsApi.getPolicy).toHaveBeenCalledWith("project-1", "model-1", "pocket-a"));
    vi.mocked(pocketsApi.refresh).mockRejectedValueOnce({
      response: { data: { detail: "Pocket refresh was refused" } },
    });
    await user.click(screen.getByRole("button", { name: en["pocketTables.drawer.refreshNow"] }));
    expect(await screen.findByText("Pocket refresh was refused")).toBeInTheDocument();
    const sqlEditor = await screen.findByRole("textbox");
    fireEvent.change(sqlEditor, { target: { value: "SELECT * FROM a WHERE active = true" } });

    // A saved, disabled schedule makes the frequency picker inaccessible until
    // the user enables scheduling. Verify that loaded policy and edits both
    // survive updates to target/pocket data without assuming a disabled control
    // can be changed.
    await user.click(screen.getByRole("tab", { name: en["pocketTables.drawer.tabSchedule"] }));
    const scheduleSwitch = screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] });
    expect(scheduleSwitch).not.toBeChecked();
    expect(screen.getByTestId("frequency-picker-select")).toHaveTextContent("Custom (0 3 * * *)");

    targets = [{ id: "target-1" }, { id: "target-2" }];
    pocket = { ...pocket, failure_reason: "refreshed" };
    view.rerender(ui());
    expect(screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] })).not.toBeChecked();
    expect(screen.getByTestId("frequency-picker-select")).toHaveTextContent("Custom (0 3 * * *)");

    // Enable the saved schedule before changing its frequency; then ensure both
    // user edits survive another same-identity target/pocket refresh.
    await user.click(screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] }));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] })).toBeChecked());
    // Bug-6014: the frequency Select is announced by its visible label.
    const frequency = screen.getByRole("combobox", { name: en["frequency.rebuildFrequencyLabel"] });
    fireEvent.mouseDown(frequency, { button: 0 });
    await waitFor(() => expect(frequency).toHaveAttribute("aria-expanded", "true"));
    await user.click(await screen.findByRole("option", { name: en["frequency.every6h"] }));
    targets = [{ id: "target-1" }, { id: "target-2" }, { id: "target-3" }];
    pocket = { ...pocket, failure_reason: "refreshed-again" };
    view.rerender(ui());

    await waitFor(() => expect(screen.getByTestId("frequency-picker-select")).toHaveTextContent(en["frequency.every6h"]));
    expect(screen.getByRole("checkbox", { name: en["pocketTables.drawer.enableScheduled"] })).toBeChecked();
    await user.click(screen.getByRole("button", { name: en["common.save"] }));
    await waitFor(() => expect(pocketsApi.updateCompound).toHaveBeenCalled());
    expect(pocketsApi.updateCompound).toHaveBeenCalledWith(
      "project-1",
      "model-1",
      "pocket-a",
      {
        definition: { defining_sql: "SELECT * FROM a WHERE active = true" },
        policy: { cron_expression: "0 */6 * * *", is_enabled: true },
      },
    );
  });

  it.each(["manual", "event"])("F3: preserves a refreshed %s trigger when saving a pending cron-only edit", async (nextTrigger) => {
    const user = userEvent.setup();
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.getPolicy).mockResolvedValue({ cron_expression: "0 5 * * *", is_enabled: true } as never);
    vi.mocked(pocketsApi.updateCompound).mockClear().mockResolvedValue(undefined as never);
    let pocket = { id: "pocket-a", target_id: "target-1", defining_sql: "SELECT * FROM a", refresh_policy: "schedule", status: "failed" };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ui = () => (
      <QueryClientProvider client={qc}><I18nContext.Provider value={en}><ConfirmProvider>
        <PocketDrawer open mode="edit" projectId="project-1" modelId="model-1" pocket={pocket as never} onClose={() => {}} />
      </ConfirmProvider></I18nContext.Provider></QueryClientProvider>
    );
    const view = render(ui());
    await waitFor(() => expect(screen.getByRole("button", { name: en["common.save"] })).toBeEnabled());
    await user.click(screen.getByRole("tab", { name: en["pocketTables.drawer.tabSchedule"] }));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: en["frequency.rebuildFrequencyLabel"] }), { button: 0 });
    await user.click(await screen.findByRole("option", { name: en["frequency.every6h"] }));
    pocket = { ...pocket, refresh_policy: nextTrigger };
    view.rerender(ui());
    expect(screen.getByRole("combobox", { name: en["pocketTables.drawer.refreshTrigger"] })).toHaveTextContent(en[nextTrigger === "manual" ? "pocketTables.drawer.refreshTriggerManual" : "pocketTables.drawer.refreshTriggerEvent"]);
    await user.click(screen.getByRole("button", { name: en["common.save"] }));
    await waitFor(() => expect(pocketsApi.updateCompound).toHaveBeenCalledWith("project-1", "model-1", "pocket-a", {
      definition: {}, policy: { cron_expression: null, is_enabled: false },
    }));
    view.unmount();
    qc.clear();
  });

  it("pluralizes pocket dry-run returned row counts for singular and plural results", async () => {
    const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
    const { I18nContext } = await import("../../i18n");
    const { ConfirmProvider } = await import("../Confirm");
    const { default: PocketDrawer } = await import("./PocketDrawer");
    const { pocketsApi } = await import("../../api/client");
    vi.mocked(pocketsApi.dryRun)
      .mockResolvedValueOnce({ ok: true, row_count: 1, elapsed_ms: 25 } as never)
      .mockResolvedValueOnce({ ok: true, row_count: 2, elapsed_ms: 25 } as never);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <ConfirmProvider>
            <PocketDrawer
              open
              mode="create"
              projectId="project-1"
              modelId="model-1"
              prefillSql="SELECT * FROM sales"
              prefillFactGroupId="sales"
              onClose={() => {}}
            />
          </ConfirmProvider>
        </I18nContext.Provider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: en["sqlEditor.dryRunButton"] }));
    expect(await screen.findByText("Dry run completed in 25ms — 1 row returned.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en["sqlEditor.dryRunButton"] }));
    expect(await screen.findByText("Dry run completed in 25ms — 2 rows returned.")).toBeInTheDocument();
    view.unmount();
    qc.clear();
  });
});
