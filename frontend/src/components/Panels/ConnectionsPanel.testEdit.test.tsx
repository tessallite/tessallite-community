// Bug-11629: after switching the connector type in the edit dialog, Test must
// test the connector Save would store, not the previously stored one. Only the
// HTTP transport is replaced, so the assertion is on the request the server gets.
import { beforeEach, describe, it, expect, vi } from "vitest";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { AxiosRequestConfig } from "axios";

const sent: AxiosRequestConfig[] = [];
let patchError: { status: number; detail: unknown } | null = null;
let deferPatch: (() => void) | null = null;
let deferEditTest: (() => void) | null = null;
let listedConnection: {
  id: string;
  display_name: string;
  connection_type: string;
  config: Record<string, unknown>;
  credentials_preview?: Record<string, unknown>;
} = { id: "c1", display_name: "Sales DB", connection_type: "postgresql", config: {} };

vi.mock("axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("axios")>();
  const adapter = async (config: AxiosRequestConfig) => {
    sent.push(config);
    const isList = config.method === "get" && /\/connections$/.test(config.url ?? "");
    if (config.method === "patch" && deferPatch) {
      await new Promise<void>((resolve) => { deferPatch = resolve; });
    }
    if (/\/test_edit$/.test(config.url ?? "") && deferEditTest) {
      await new Promise<void>((resolve) => { deferEditTest = resolve; });
    }
    if (patchError && config.method === "patch") {
      return Promise.reject(Object.assign(new Error(`Request failed with status code ${patchError.status}`), {
        response: { status: patchError.status, data: { detail: patchError.detail }, headers: {}, config },
        config,
        isAxiosError: true,
      }));
    }
    return {
      data: isList
        ? [listedConnection]
        : { ok: true },
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    };
  };
  const create = (cfg: AxiosRequestConfig = {}) => actual.default.create({ ...cfg, adapter });
  return { ...actual, default: { ...actual.default, create } };
});

vi.mock("../../auth/explorerPrivileges", () => ({ canPerform: () => true }));

import ConnectionsPanel from "./ConnectionsPanel";
import { ConfirmProvider } from "../Confirm";

describe("ConnectionsPanel edit Test payload", () => {
  beforeEach(() => {
    sent.length = 0;
    patchError = null;
    deferPatch = null;
    deferEditTest = null;
    listedConnection = { id: "c1", display_name: "Sales DB", connection_type: "postgresql", config: {}, credentials_preview: { host: "host", port: 5432, database: "db", username: "user" } };
  });

  const legacy = "ODBC Driver 17 for SQL Server";
  const bundled = "ODBC Driver 18 for SQL Server";
  it.each([
    { scenario: "convert with defaults", convert: true },
    { scenario: "convert with explicit settings", convert: true, replacement: bundled, choice: "Enabled" },
    { scenario: "replace the credential driver", driver: legacy, replacement: bundled },
    { scenario: "clear both driver overrides", driver: legacy, fallback: "FreeTDS", replacement: "" },
    { scenario: "keep the custom credential driver", driver: "FreeTDS", fallback: bundled },
    { scenario: "keep default encryption" },
    { scenario: "keep a config driver with null encryption", fallback: "FreeTDS", encrypt: null },
    { scenario: "return to SQL Server", driver: "FreeTDS", encrypt: true, switchBack: true },
    { scenario: "keep encryption enabled", encrypt: true },
    { scenario: "keep encryption disabled", encrypt: false },
    { scenario: "disable encryption", choice: "Disabled", encrypt: true },
    { scenario: "enable encryption", choice: "Enabled", encrypt: false },
    { scenario: "restore default encryption", choice: "Use driver default", encrypt: false },
  ])("uses the same SQL Server settings for Test and Save to $scenario", {
    meta: { issues: ["Bug-14593", "Bug-18300", "Bug-18301", "Bug-18452"] },
  }, async ({ driver, fallback, replacement, encrypt, choice, switchBack, convert }) => {
    if (convert) {
      listedConnection.config = { driver: legacy, encrypt: false, name: "seed" };
    } else {
      listedConnection.connection_type = "sqlserver";
      listedConnection.credentials_preview = { ...listedConnection.credentials_preview, port: 1433, driver };
      listedConnection.config = { driver: fallback, encrypt, trust_server_certificate: true, name: "seed" };
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(dialog.getByRole("textbox", { name: /display name/i }), { target: { value: "Sales" } });
    const credentials = { host: "sql.example.com", database: "sales", username: "reader", password: "replacement" };
    if (convert) {
      await userEvent.click(dialog.getAllByRole("combobox")[0]);
      await userEvent.click(screen.getByRole("option", { name: "SQL Server" }));
      for (const [key, value] of Object.entries(credentials)) {
        fireEvent.change(dialog.getByLabelText(new RegExp(key, "i"), { selector: "input" }), { target: { value } });
      }
    }
    if (switchBack) {
      for (const name of ["BigQuery", "SQL Server"]) {
        await userEvent.click(dialog.getAllByRole("combobox")[0]);
        await userEvent.click(screen.getByRole("option", { name }));
      }
    }
    const field = dialog.getByRole("textbox", { name: "ODBC Driver" });
    expect(field).toHaveValue(driver ?? fallback ?? "");
    if (replacement !== undefined) fireEvent.change(field, { target: { value: replacement } });
    const tls = dialog.getByRole("combobox", { name: "Encrypt Connection" });
    expect(tls).toHaveTextContent(encrypt == null ? "Use driver default" : encrypt ? "Enabled" : "Disabled");
    if (choice) {
      await userEvent.click(tls);
      await userEvent.click(screen.getByRole("option", { name: choice }));
    }
    fireEvent.click(dialog.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(sent.some((c) => /\/test_edit$/.test(c.url ?? ""))).toBe(true));
    fireEvent.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    for (const request of sent.filter((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))) {
      const body = JSON.parse(request.data as string);
      if (convert) {
        expect(body.connection_type).toBe("sqlserver");
        expect(body.credentials).toEqual({ ...credentials, port: 1433 });
      } else {
        expect(body.credentials).not.toHaveProperty("password");
        expect(body.credentials.driver).toBe(replacement === undefined ? undefined : "__CLEAR__");
      }
      expect(body.config.driver).toBe((replacement ?? fallback) || undefined);
      expect(body.config).toMatchObject({ trust_server_certificate: !convert, name: "seed" });
      const expected = choice === "Use driver default" ? undefined : choice ? choice === "Enabled" : encrypt ?? undefined;
      expect(body.config.encrypt).toBe(expected);
    }
  });

  it.each(["postgresql", "jdbc"])("sends a newly selected connector type with Test and Save from %s", async (connectionType) => {
    listedConnection.connection_type = connectionType;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getAllByRole("combobox")[0]);
    await userEvent.click(screen.getByRole("option", { name: "BigQuery" }));
    await userEvent.type(screen.getByRole("textbox", { name: /Project ID/ }), "my-gcp-project");
    fireEvent.change(screen.getByPlaceholderText('{"type":"service_account","project_id":"..."}'), {
      target: { value: '{"type":"service_account"}' },
    });
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(sent.some((c) => /\/test_edit$/.test(c.url ?? ""))).toBe(true));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    for (const request of sent.filter((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))) {
      expect(JSON.parse(request.data as string)).toMatchObject({ connection_type: "bigquery" });
    }
  });

  it.each(["jdbc", "hadoop_spark", "postgresql"])("retains an unchanged %s type on Test and Save", async (connectionType) => {
    // Bug-12010: writing the legacy type is invalid; omitting it keeps stored credentials.
    listedConnection = {
      id: "c1", display_name: "Sales DB", connection_type: connectionType,
      config: { schema: "reporting", name: "seed-tag" },
      credentials_preview: {
        host: "stored-source", port: 10000, database: "sales",
        auth_method: "LDAP", username: "reader",
      },
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const host = await screen.findByRole("textbox", { name: /Host/ });
    expect(host).toHaveValue("stored-source");
    await userEvent.clear(host);
    await userEvent.type(host, "edited-source");
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(sent.some((c) => /\/test_edit$/.test(c.url ?? ""))).toBe(true));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    for (const request of sent.filter((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))) {
      const body = JSON.parse(request.data as string);
      expect(body).not.toHaveProperty("connection_type");
      expect(body.credentials).toMatchObject({ host: "edited-source", database: "sales" });
      expect(body.credentials).not.toHaveProperty("password");
      expect(body.config).toMatchObject({ schema: "reporting", name: "seed-tag" });
    }
  });

  it("saves and tests an edited BigQuery project without a stale config override", async () => {
    // Bug-11790: the executor reads config.project_id before credentials.project_id.
    listedConnection = {
      id: "c1", display_name: "Sales DB", connection_type: "bigquery",
      config: { project_id: "old-project", location: "EU", name: "seed-tag" },
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const project = await screen.findByRole("textbox", { name: /Project ID/ });
    expect(project).toHaveValue("old-project");
    await userEvent.clear(project);
    await userEvent.type(project, "edited-project");
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(sent.some((c) => /\/test_edit$/.test(c.url ?? ""))).toBe(true));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    for (const request of sent.filter((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))) {
      const body = JSON.parse(request.data as string);
      expect(body.credentials.project_id).toBe("edited-project");
      expect(body.config.project_id).toBeUndefined();
      expect(body.config).toMatchObject({ location: "EU", name: "seed-tag" });
    }
  });

  function renderBigQueryEdit(storedCap: number | string) {
    listedConnection = {
      id: "c1", display_name: "Sales DB", connection_type: "bigquery",
      config: { bq_max_bytes_billed: storedCap, location: "EU" },
      credentials_preview: { project_id: "p" },
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
  }

  async function savedBigQueryConfig() {
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    return JSON.parse(sent.find((c) => c.method === "patch")!.data as string).config;
  }

  it.each([
    ["1000000000000", 1000000000000],
    ["9007199254740991", 9007199254740991],
    ["9007199254740993", "9007199254740993"],
    ["9007199254740995", "9007199254740995"],
    ["", undefined],
  ])("shows the BigQuery cost cap in force and saves %j as the new cap", async (entered, saved) => {
    // Bug-14653, Bug-19247: administrators see, set and remove the
    // per-connection cap, and a cap beyond a browser number's exact range is
    // sent as its exact decimal text.
    renderBigQueryEdit(10737418240);
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const cap = await screen.findByRole("textbox", { name: /Maximum bytes billed/ });
    expect(cap).toHaveValue("10737418240");
    fireEvent.change(cap, { target: { value: entered } });
    const config = await savedBigQueryConfig();
    expect(config.bq_max_bytes_billed).toBe(saved);
    expect(config).toMatchObject({ location: "EU" });
  });

  it("blocks test and save for byte caps that could round or clear the limit", async () => {
    renderBigQueryEdit(10737418240);
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    const cap = await screen.findByRole("textbox", { name: /Maximum bytes billed/ });
    for (const value of ["9007199254740995.0", "9.007199254740995e15", "1.00000000000000001", "0", "-1"]) {
      fireEvent.change(cap, { target: { value } });
      expect(cap).toHaveAccessibleDescription(/positive whole number of bytes using digits only/);
      expect(screen.getByRole("button", { name: "Test" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    }
    expect(sent.some((c) => c.method === "patch")).toBe(false);
  });

  it("keeps a large stored cap exact when an unrelated field is saved", async () => {
    // Bug-19247: the server returns a cap beyond the exact range as text.
    renderBigQueryEdit("9007199254740995");
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    await screen.findByRole("textbox", { name: /Maximum bytes billed/ });
    fireEvent.change(screen.getByRole("textbox", { name: /display name/i }), { target: { value: "Sales" } });
    const config = await savedBigQueryConfig();
    expect(config.bq_max_bytes_billed).toBe("9007199254740995");
  });

  it("keeps a late save for A from closing the currently edited B dialog", async () => {
    listedConnection = { id: "A", display_name: "Connection A", connection_type: "postgresql", config: {}, credentials_preview: { host: "host", port: 5432, database: "db", username: "user" } };
    const saved = listedConnection;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<QueryClientProvider client={qc}><ConfirmProvider><MemoryRouter initialEntries={["/projects/p1"]}><Routes><Route path="/projects/:projectId" element={<ConnectionsPanel />} /></Routes></MemoryRouter></ConfirmProvider></QueryClientProvider>);
    await screen.findByText("Connection A");
    deferPatch = () => {};
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    let dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.some((c) => c.method === "patch")).toBe(true));
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    saved.id = "B"; saved.display_name = "Connection B";
    qc.setQueryData(["connections", "p1"], [saved]);
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "Edit Connection" })).toBeInTheDocument();
    const release = deferPatch;
    release?.();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: /display name/i })).toHaveValue("Connection B");
  });

  it.each(["Save", "Test"])("F2: captures A's payload before a paused %s resumes while editing B", async (action) => {
    const connectionA = { ...listedConnection, id: "A", display_name: "Connection A", config: { schema: "schema_a" } };
    const connectionB = { ...listedConnection, id: "B", display_name: "Connection B", config: { schema: "schema_b" }, credentials_preview: { host: "host-b", database: "db-b", username: "user-b" } };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } } });
    qc.setQueryData(["connections", "p1"], [connectionA, connectionB]);
    const view = render(<QueryClientProvider client={qc}><ConfirmProvider><MemoryRouter initialEntries={["/projects/p1"]}><Routes><Route path="/projects/:projectId" element={<ConnectionsPanel />} /></Routes></MemoryRouter></ConfirmProvider></QueryClientProvider>);
    try {
      fireEvent.click(screen.getAllByTestId("EditIcon")[0].closest("button")!);
      let dialog = await screen.findByRole("dialog");
      fireEvent.change(within(dialog).getByRole("textbox", { name: /Host/ }), { target: { value: "host-a-edited" } });
      fireEvent.change(within(dialog).getByLabelText(/Password/, { selector: "input" }), { target: { value: "secret-a-edited" } });
      act(() => onlineManager.setOnline(false));
      fireEvent.click(within(dialog).getByRole("button", { name: action }));
      await waitFor(() => expect(qc.getMutationCache().getAll().some((mutation) => mutation.state.isPaused)).toBe(true));
      expect(sent.filter((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))).toHaveLength(0);
      // Inputs remain editable while offline; later changes also belong to
      // the next submission, never to the already queued request.
      fireEvent.change(within(dialog).getByRole("textbox", { name: /Host/ }), { target: { value: "changed-after-submit" } });
      await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      fireEvent.click(screen.getAllByTestId("EditIcon")[1].closest("button")!);
      dialog = await screen.findByRole("dialog");
      fireEvent.change(within(dialog).getByLabelText(/Password/, { selector: "input" }), { target: { value: "secret-b-edited" } });
      await act(async () => { onlineManager.setOnline(true); await qc.resumePausedMutations(); });
      await waitFor(() => expect(sent.some((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))).toBe(true));
      const request = sent.find((c) => c.method === "patch" || /\/test_edit$/.test(c.url ?? ""))!;
      expect(request.url).toMatch(new RegExp(`/connections/A${action === "Test" ? "/test_edit" : ""}$`));
      expect(JSON.parse(request.data as string)).toMatchObject({
        credentials: { host: "host-a-edited", password: "secret-a-edited" }, config: { schema: "schema_a" },
        ...(action === "Save" ? { display_name: "Connection A" } : {}),
      });
      expect(within(screen.getByRole("dialog")).getByRole("textbox", { name: /display name/i })).toHaveValue("Connection B");
    } finally {
      act(() => onlineManager.setOnline(true));
      view.unmount();
      qc.clear();
    }
  });

  it("ignores a late credential-test result after closing and reopening the same connection", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<QueryClientProvider client={qc}><ConfirmProvider><MemoryRouter initialEntries={["/projects/p1"]}><Routes><Route path="/projects/:projectId" element={<ConnectionsPanel />} /></Routes></MemoryRouter></ConfirmProvider></QueryClientProvider>);
    await screen.findByText("Sales DB");
    deferEditTest = () => {};
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    let dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Test" }));
    await waitFor(() => expect(sent.some((c) => /\/test_edit$/.test(c.url ?? ""))).toBe(true));
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    dialog = await screen.findByRole("dialog");
    deferEditTest?.();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(within(dialog).queryByText(/connection test passed/i)).toBeNull();
  });

  // Bug-9156: the dialog is reused for every connection, so a failed save must
  // not greet the next edit.
  it.each([
    { status: 500, detail: "boom", displayed: "Failed to update connection." },
    {
      status: 409,
      detail: {
        code: "CALENDAR_STORAGE_INCOMPATIBLE",
        message: "Calendar storage 'reporting.fin_cal' is missing or incompatible with this version.",
      },
      displayed: "Calendar storage 'reporting.fin_cal' is missing or incompatible with this version.",
    },
  ])("displays the save failure for HTTP $status and clears it on the next edit", async ({ status, detail, displayed }) => {
    patchError = { status, detail };
    listedConnection = {
      id: "c1", display_name: "Sales DB", connection_type: "postgresql",
      config: { schema: "reporting" },
      credentials_preview: { host: "stored-source", port: 5432, database: "sales", username: "reader" },
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ConfirmProvider>
          <MemoryRouter initialEntries={["/projects/p1"]}>
            <Routes>
              <Route path="/projects/:projectId" element={<ConnectionsPanel />} />
            </Routes>
          </MemoryRouter>
        </ConfirmProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Sales DB");
    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    let dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByText(displayed)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(screen.getByTestId("EditIcon").closest("button")!);
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByText(displayed)).toBeNull();
  });
});
