import browserDefaults from "../../api/browserDefaults.fixture.json";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// useModel/useProject hit the API; stub them with deployed slugs.
vi.mock("../../api/hooks", () => ({
  useModel: () => ({ data: { slug: "modelx" }, isLoading: false }),
  useProject: () => ({ data: { slug: "project1" }, isLoading: false }),
}));

// EndpointsPanel is a large MUI tree that is re-imported (vi.resetModules) and
// re-rendered for each host scenario; a cold render can exceed the 10s default.
vi.setConfig({ testTimeout: 30000 });

const WARNING_RE = /gateway's public address is not configured/i;
const EDGE_WARNING_RE = /public Tessallite address is not configured/i;

const originalLocation = window.location;

function setHost(hostname: string, protocol = "https:") {
  setOrigin(`${protocol}//${hostname}`);
}

function setOrigin(origin: string) {
  const location = new URL(origin);
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      hostname: location.hostname,
      protocol: location.protocol,
      port: location.port,
      origin: location.origin,
    },
  });
}

// EndpointsPanel resolves the gateway address at module-load time (Vite bakes
// the build-args in then). Re-import the module per test after configuring the
// host so the module-level constants reflect the scenario under test.
async function renderPanel() {
  vi.resetModules();
  const mod = await import("./EndpointsPanel");
  const EndpointsPanel = mod.default;
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter
        initialEntries={["/p/project-1/m/model-1"]}
      >
        <Routes>
          <Route path="/p/:projectId/m/:modelId" element={<EndpointsPanel />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Public addresses come from configuration only; each test states its own.
beforeEach(() => {
  localStorage.clear();
  localStorage.setItem("tess.systemDefaults.v2", JSON.stringify(browserDefaults));
  vi.stubEnv("VITE_GATEWAY_URL", "");
  vi.stubEnv("VITE_GATEWAY_JDBC_HOST", "");
  vi.stubEnv("VITE_MODEL_SERVICE_URL", "");
  vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
  vi.stubEnv("VITE_GATEWAY_JDBC_PORT", "");
  vi.stubEnv("VITE_PLUGIN_PUBLIC_URL", "");
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  localStorage.clear();
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
});

describe("EndpointsPanel gateway address resolution", () => {
  // The first renderPanel() in the file pays the whole EndpointsPanel module
  // graph import (MUI et al.); under full-suite parallel load this exceeds the
  // 30 s default. Assertions are unchanged — only the budget is raised.
  it.each([
    ["cloud.tessallite.io", "https:"],
    ["localhost", "http:"],
  ])("shows a placeholder and a warning, never the browser host, when no gateway address is configured (%s)", async (host, protocol) => {
    setHost(host, protocol);
    await renderPanel();
    // Warning renders in both the JDBC and XMLA endpoint panels.
    expect(screen.getAllByText(WARNING_RE).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Host: <gateway_host>").length).toBeGreaterThan(0);
    expect(screen.queryByText(new RegExp(`Host: ${host}`))).not.toBeInTheDocument();
    expect(screen.queryByText(/:8080/)).not.toBeInTheDocument();
  }, 120_000);

  it("uses the configured build values without a warning", async () => {
    setHost("localhost", "http:");
    vi.stubEnv("VITE_GATEWAY_URL", "https://gw.example.com:8080/");
    vi.stubEnv("VITE_GATEWAY_JDBC_HOST", "gw.example.com");
    localStorage.setItem("tenant_id", "acme-demo");
    await renderPanel();
    expect(screen.queryByText(WARNING_RE)).not.toBeInTheDocument();
    expect(screen.getAllByText("Host: gw.example.com").length).toBeGreaterThan(0);
    const excelTabs = screen.getAllByText(/^Excel$/);
    fireEvent.click(excelTabs[excelTabs.length - 1]);
    expect(screen.getByText(/https:\/\/gw\.example\.com:8080\/api\/v1\/xmla\//)).toBeInTheDocument();
  });

  it("shows Community installation addresses and remapped ports independently of the browser", async () => {
    setOrigin("http://localhost:3000");
    vi.stubGlobal("tessallitePublicEndpoints", {
      edge: "https://analytics.example.com:8443",
      xmla: "http://bi.example.com:18080",
      jdbcHost: "bi.example.com",
      jdbcPort: "15433",
      addin: "https://office.example.com:13443",
    });
    localStorage.setItem("tenant_id", "acme-demo");
    await renderPanel();
    expect(screen.queryByText(WARNING_RE)).not.toBeInTheDocument();
    expect(screen.queryByText(EDGE_WARNING_RE)).not.toBeInTheDocument();
    expect(screen.getAllByText("Host: bi.example.com").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Port: 15433/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/https:\/\/analytics\.example\.com:8443\/query-router/).length).toBeGreaterThan(0);
    expect(screen.getByText(/"TESSALLITE_URL": "https:\/\/analytics\.example\.com:8443"/)).toBeInTheDocument();
    const excelTabs = screen.getAllByText(/^Excel$/);
    fireEvent.click(excelTabs[excelTabs.length - 1]);
    expect(screen.getByText(/http:\/\/bi\.example\.com:18080\/api\/v1\/xmla\//)).toBeInTheDocument();
    fireEvent.click(screen.getByText("Excel Plugin"));
    expect(screen.getByLabelText("Server URL")).toHaveValue("https://office.example.com:13443");
  });

  it("does not warn and uses the configured host when a settings override exists", async () => {
    // Admin pinned the gateway address via Settings — reliable, no warning.
    setHost("cloud.tessallite.io");
    localStorage.setItem(
      "builder.settings.gatewayHttpUrl",
      "https://sql.cloud.tessallite.io:8080",
    );
    localStorage.setItem(
      "builder.settings.gatewayJdbcHost",
      "sql.cloud.tessallite.io",
    );
    await renderPanel();
    expect(screen.queryByText(WARNING_RE)).not.toBeInTheDocument();
    expect(
      screen.getAllByText("Host: sql.cloud.tessallite.io").length,
    ).toBeGreaterThan(0);
  });

  it("Power BI section shows PostgreSQL connector (port 5433) with tenant slug as database", async () => {
    setHost("cloud.tessallite.io");
    localStorage.setItem("tenant_id", "acme-demo");
    localStorage.setItem(
      "builder.settings.gatewayHttpUrl",
      "https://sql.cloud.tessallite.io:8080",
    );
    localStorage.setItem(
      "builder.settings.gatewayJdbcHost",
      "sql.cloud.tessallite.io",
    );

    await renderPanel();

    // Power BI tab (default tab=0 in XMLA accordion) shows PostgreSQL recipe
    // with the JDBC host, port 5433, and tenant slug as the database name.
    // The instructions are rendered inside a pre block.
    expect(
      screen.getByText(/Server: sql\.cloud\.tessallite\.io:5433/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/PostgreSQL database/),
    ).toBeInTheDocument();

    // The Power BI chip shows "Database: acme-demo" (tenant slug only).
    const dbChips = screen.getAllByText(/Database: acme-demo/);
    const hasTenantOnlyChip = dbChips.some(
      (el) => el.textContent === "Database: acme-demo",
    );
    expect(hasTenantOnlyChip).toBe(true);

    // Power BI section must NOT contain XMLA URL or MSOLAP connection string.
    expect(
      screen.queryByText(/Provider=MSOLAP/),
    ).not.toBeInTheDocument();

    // Bug-7314: SSO users must be told to use a Personal Access Token as the
    // password. The note appears in the Power BI section.
    expect(
      screen.getAllByText(/Personal Access Token/i).length,
    ).toBeGreaterThan(0);
  });

  it("Power BI live tab gives the Analysis Services connection with Windows sign-in (Bug-10554)", async () => {
    setHost("cloud.tessallite.io");
    localStorage.setItem("tenant_id", "acme-demo");
    localStorage.setItem(
      "builder.settings.gatewayHttpUrl",
      "https://sql.cloud.tessallite.io:8080",
    );

    await renderPanel();

    const liveTabs = screen.getAllByText(/^Power BI live \(Analysis Services\)$/);
    fireEvent.click(liveTabs[0]);

    expect(screen.getByText(/SQL Server Analysis Services database/)).toBeInTheDocument();
    expect(
      screen.getByText(/Server: https:\/\/sql\.cloud\.tessallite\.io:8080\/api\/v1\/xmla\/acme-demo/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Database: acme-demo__project1__modelx/)).toBeInTheDocument();
    expect(screen.getByText(/runas \/netonly \/user:EMAIL/)).toBeInTheDocument();
    expect(screen.getByText(/Choose Use my current credentials/)).toBeInTheDocument();
    expect(screen.queryByText(/Use alternate credentials/)).toBeNull();
    const guide = screen.getByText("Open the Power BI connection guide").closest("a");
    expect(guide).toHaveAttribute("href", "/help/integrations/powerbi-connection-guide.html#connect-with-the-analysis-services-connector-live-connection");
  });

  it("Excel section still shows tenantless XMLA server URL", async () => {
    setHost("cloud.tessallite.io");
    localStorage.setItem("tenant_id", "acme-demo");
    localStorage.setItem(
      "builder.settings.gatewayHttpUrl",
      "https://sql.cloud.tessallite.io:8080",
    );
    localStorage.setItem(
      "builder.settings.gatewayJdbcHost",
      "sql.cloud.tessallite.io",
    );

    await renderPanel();

    // Switch to the Excel tab inside the XMLA accordion to render
    // the Excel instructions. MUI Tab buttons have role="tab".
    const excelTabs = screen.getAllByText(/^Excel$/);
    // Click the last one — the XMLA accordion's Excel tab.
    fireEvent.click(excelTabs[excelTabs.length - 1]);

    // Excel instructions should contain the tenantless XMLA server URL.
    const excelUrl = "https://sql.cloud.tessallite.io:8080/api/v1/xmla/";
    expect(
      screen.getByText(new RegExp(excelUrl.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))),
    ).toBeInTheDocument();
    // Bug-10303: Excel lists tenant__project__model, not the bare tenant.
    expect(
      screen.getByText(/Select catalog\/database: acme-demo__project1__modelx/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Select model\/cube: acme-demo__project1__modelx/),
    ).toBeInTheDocument();
  });

  it("falls back to the default JDBC port when VITE_GATEWAY_JDBC_PORT is empty", async () => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_GATEWAY_JDBC_PORT", "");
    await renderPanel();
    expect(screen.getAllByText("Port: 5433").length).toBeGreaterThan(0);
    expect(screen.getByText(/host=<gateway_host> port=5433/)).toBeInTheDocument();
  });
});

describe("EndpointsPanel REST API address resolution", () => {
  it.each([
    "http://cleo:3000",
    "https://app.example.com:8443",
  ])("uses the configured public Edge /query-router route across curl, Python, and Explain at %s", async (origin) => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", origin);
    await renderPanel();

    const executeUrl = `${origin}/query-router/api/v1/execute`;
    const explainUrl = `${origin}/query-router/api/v1/explain`;

    expect(screen.queryByText(EDGE_WARNING_RE)).not.toBeInTheDocument();
    expect(screen.getByText(new RegExp(executeUrl.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")))).toBeInTheDocument();
    expect(screen.queryByText(/:8002\//)).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("tab", { name: "Python" })[0]);
    expect(screen.getByText(new RegExp(executeUrl.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")))).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "Explain" }));
    expect(screen.getByText(new RegExp(explainUrl.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")))).toBeInTheDocument();

    for (const link of screen.getAllByRole("link")) {
      expect(new URL(link.getAttribute("href") ?? "", origin).pathname).not.toMatch(/\/(docs|openapi\.json|redoc)$/);
    }
  });

  it("shows a placeholder and a warning instead of the browser origin when no Edge address is configured", async () => {
    setOrigin("http://cleo:3000");
    await renderPanel();

    expect(screen.getAllByText(EDGE_WARNING_RE).length).toBeGreaterThan(0);
    expect(screen.getByText(/<tessallite_url>\/query-router\/api\/v1\/execute/)).toBeInTheDocument();
    expect(screen.queryByText(/cleo:3000/)).not.toBeInTheDocument();
  });

  it("labels the example REST calls as REST in usage records, not as JDBC", async () => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "https://edge.example.com");
    await renderPanel();

    const tabs = [null, ...screen.getAllByRole("tab", { name: "Python" }).slice(0, 1), screen.getByRole("tab", { name: "Explain" })];
    for (const tab of tabs) {
      if (tab) fireEvent.click(tab);
      const code = screen.getByText(/query-router\/api\/v1\/(execute|explain)/).textContent ?? "";
      expect(code).toMatch(/"client_kind": "rest"/);
      expect(code).not.toMatch(/"protocol"/);
    }
  });

  it("uses the configured public Edge address when the app is opened on localhost", async () => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "http://cleo:3000");
    await renderPanel();

    expect(screen.getByText(/http:\/\/cleo:3000\/query-router\/api\/v1\/execute/)).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("tab", { name: "Python" })[0]);
    expect(screen.getByText(/http:\/\/cleo:3000\/query-router\/api\/v1\/execute/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Explain" }));
    expect(screen.getByText(/http:\/\/cleo:3000\/query-router\/api\/v1\/explain/)).toBeInTheDocument();
    expect(screen.queryByText(/localhost:3000\/query-router/)).not.toBeInTheDocument();
  });

  it("respects configured VITE_QUERY_ROUTER_URL and strips trailing slashes", async () => {
    setOrigin("https://app.example.com");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "https://edge.example.com/query-router/");
    await renderPanel();

    expect(
      screen.getByText(/https:\/\/edge\.example\.com\/query-router\/api\/v1\/execute/),
    ).toBeInTheDocument();
  });

  it("respects operator api_base_overrides and explicit user settings overrides without duplicating /api/v1", async () => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
    localStorage.setItem(
      "tess.systemDefaults.v2",
      JSON.stringify({
        ...browserDefaults,
        apiBaseOverrides: { query_router: "https://operator-router.example.com" },
      }),
    );
    const first = await renderPanel();
    expect(
      screen.getByText(/https:\/\/operator-router\.example\.com\/api\/v1\/execute/),
    ).toBeInTheDocument();
    first.unmount();

    localStorage.setItem(
      "builder.settings.queryRouterUrl",
      "https://custom-router.example.com/api/v1/",
    );
    await renderPanel();
    expect(
      screen.getByText(/https:\/\/custom-router\.example\.com\/api\/v1\/execute/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\/api\/v1\/api\/v1/)).not.toBeInTheDocument();

    localStorage.setItem(
      "builder.settings.queryRouterUrl",
      "https://updated-router.example.com/query-router",
    );
    fireEvent(window, new Event("builder-settings-changed"));
    expect(
      await screen.findByText(/https:\/\/updated-router\.example\.com\/query-router\/api\/v1\/execute/),
    ).toBeInTheDocument();
  });
});

describe("EndpointsPanel copy behaviour on HTTP origins", () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  const originalExecCommand = Object.getOwnPropertyDescriptor(document, "execCommand");

  afterEach(() => {
    if (originalClipboard) {
      Object.defineProperty(navigator, "clipboard", originalClipboard);
    } else {
      Reflect.deleteProperty(navigator, "clipboard");
    }
    if (originalExecCommand) {
      Object.defineProperty(document, "execCommand", originalExecCommand);
    } else {
      Reflect.deleteProperty(document, "execCommand");
    }
  });

  it("copies snippets through the fallback path when navigator.clipboard is unavailable on HTTP", async () => {
    setOrigin("http://cleo:3000");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "http://cleo:3000");
    localStorage.setItem("tenant_id", "example-tenant");
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });

    const copiedTexts: string[] = [];
    const execCommand = vi.fn((command: string) => {
      if (command !== "copy") return false;
      const active = document.activeElement as HTMLTextAreaElement | null;
      copiedTexts.push(active?.value ?? "");
      return true;
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });

    await renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("button", { name: "Copied to clipboard" })).toBeInTheDocument();
    expect(copiedTexts).toHaveLength(1);
    expect(copiedTexts[0]).toContain("http://cleo:3000/query-router/api/v1/execute");

    fireEvent.click(screen.getByRole("button", { name: /^MCP Server/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Copy" }));
    await waitFor(() => expect(copiedTexts).toHaveLength(2));
    const { env } = JSON.parse(copiedTexts[1]).mcpServers.tessallite;
    expect(env.TESSALLITE_URL).toBe("http://cleo:3000");
    expect(env.TESSALLITE_TENANT_ID).toBe("example-tenant");
  });

  it("indicates manual copy instead of claiming success when all copy APIs fail", async () => {
    setOrigin("http://cleo:3000");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "http://cleo:3000");
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: vi.fn(() => false),
    });

    await renderPanel();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));

    expect(await screen.findByRole("status")).toHaveTextContent(/press Ctrl\+C/i);
    expect(screen.queryByRole("button", { name: "Copied to clipboard" })).not.toBeInTheDocument();
    expect(window.getSelection()?.toString()).toContain(
      "http://cleo:3000/query-router/api/v1/execute",
    );
  });
});

describe("EndpointsPanel MCP configuration", () => {
  it.each([
    ["http://localhost:3000", "", "<tessallite_url>"],
    ["https://app.example.com:8443", "   ", "<tessallite_url>"],
    ["http://localhost:3000", "https://analytics.example.com:8443/", "https://analytics.example.com:8443"],
  ])(
    "copies an MCP configuration from the app at %s with public address %j",
    async (origin, configured, expectedUrl) => {
      setOrigin(origin);
      vi.stubEnv("VITE_MODEL_SERVICE_URL", configured);
      localStorage.setItem("tenant_id", "example-tenant");
      localStorage.setItem("builder.settings.queryRouterUrl", "http://internal.example:8002");
      const clipboard = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
      const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText: clipboard },
      });

      try {
        await renderPanel();
        fireEvent.click(screen.getByRole("button", { name: /^MCP Server/ }));
        fireEvent.click(await screen.findByRole("button", { name: "Copy" }));
        await waitFor(() => expect(clipboard).toHaveBeenCalledOnce());
        const { env } = JSON.parse(clipboard.mock.calls[0][0]).mcpServers.tessallite;
        expect(env.TESSALLITE_URL).toBe(expectedUrl);
        expect(env.TESSALLITE_TENANT_ID).toBe("example-tenant");
        expect(env).not.toHaveProperty("TESSALLITE_QUERY_URL");
        expect(env).not.toHaveProperty("TESSALLITE_SCHEDULER_URL");
      } finally {
        if (originalClipboard) {
          Object.defineProperty(navigator, "clipboard", originalClipboard);
        } else {
          Reflect.deleteProperty(navigator, "clipboard");
        }
      }
    },
  );
});

// The add-in has one manifest source, excel-plugin/manifest.xml.template. The
// panel downloads the deployed manifest the image publishes, and renders a
// custom one from the published template; it keeps no copy of its own.
const manifestTemplate = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), "../../../../excel-plugin/manifest.xml.template"),
  "utf8",
);
const DEPLOYED_MANIFEST = manifestTemplate
  .split("${PLUGIN_BASE_URL}").join("https://deployed.example.com:3443")
  .split("${PLUGIN_MANIFEST_VERSION}").join("1.2.3.0");

describe("EndpointsPanel Excel manifest downloads", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("renders the add-in's own template for a custom address", async () => {
    vi.stubEnv("VITE_TESSALLITE_VERSION", "9.7.3-rc.4");
    vi.resetModules();
    const { renderManifestTemplate } = await import("./EndpointsPanel");
    const manifest = renderManifestTemplate(manifestTemplate, " https://cloud.tessallite.io/ ");

    expect(manifest).not.toContain("${");
    expect(manifest).toContain(
      'DefaultValue="https://cloud.tessallite.io/excel-plugin/functions.iife.js"',
    );
    expect(manifest).toContain("<Version>9.7.3.4</Version>");
  });

  async function downloadFrom(button: string, responses: Record<string, Response>) {
    const fetchMock = vi.fn(async (path: string) => responses[path] ?? new Response("", { status: 404 }));
    vi.stubGlobal("fetch", fetchMock);
    const createObjectURL = vi.fn((_blob: Blob) => "blob:manifest");
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: createObjectURL });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
    vi.stubEnv("VITE_PLUGIN_PUBLIC_URL", "https://custom.example.com:3443");

    await renderPanel();
    fireEvent.click(screen.getByText("Excel Plugin"));
    fireEvent.click(screen.getByRole("button", { name: button }));
    return { fetchMock, createObjectURL };
  }

  async function blobText(blob: Blob): Promise<string> {
    return new Promise((resolveText, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolveText(String(reader.result));
      reader.onerror = () => reject(reader.error);
      reader.readAsText(blob);
    });
  }

  it("downloads the deployed manifest exactly as this deployment publishes it", async () => {
    const { fetchMock, createObjectURL } = await downloadFrom("Download Deployed Manifest", {
      "/excel-plugin/manifest.xml": new Response(DEPLOYED_MANIFEST),
    });
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledOnce());
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/excel-plugin/manifest.xml"]);
    expect(await blobText(createObjectURL.mock.calls[0][0])).toBe(DEPLOYED_MANIFEST);
  });

  it("downloads a custom manifest rendered from the published template for the Server URL", async () => {
    // Every build bakes in the release version (vite.config.ts, the Dockerfiles);
    // the test environment has none, so this case supplies it.
    vi.stubEnv("VITE_TESSALLITE_VERSION", "2.0.0");
    const { fetchMock, createObjectURL } = await downloadFrom("Download Custom Manifest", {
      "/excel-plugin/manifest.xml.template": new Response(manifestTemplate),
    });
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledOnce());
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/excel-plugin/manifest.xml.template"]);
    const xml = await blobText(createObjectURL.mock.calls[0][0]);
    expect(xml).toContain('DefaultValue="https://custom.example.com:3443/excel-plugin/index.html"');
    expect(xml).toContain("<Version>2.0.0.9999</Version>");
    expect(xml).not.toContain("deployed.example.com");
    expect(xml).not.toContain("${");
  });

  it("reports a failure instead of saving the add-in page nginx returns for a missing file", async () => {
    const { createObjectURL } = await downloadFrom("Download Deployed Manifest", {
      "/excel-plugin/manifest.xml": new Response("<!doctype html><html></html>"),
    });
    expect(await screen.findByText(/manifest could not be downloaded/i)).toBeInTheDocument();
    expect(createObjectURL).not.toHaveBeenCalled();
  });
});

// Bug-10601 / Bug-10152: the downloadable Excel manifest's add-in address comes
// from configuration (PLUGIN_PUBLIC_URL -> VITE_PLUGIN_PUBLIC_URL), never from
// the browser address. The old code turned http://localhost:3000 into
// https://localhost:3443 and otherwise used the page origin, so a stack opened
// by machine name produced a plain-HTTP add-in address that Office refuses.
describe("EndpointsPanel Excel manifest address (Bug-10601)", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  async function openExcelPluginServerUrl(): Promise<HTMLInputElement> {
    await renderPanel();
    fireEvent.click(screen.getByText("Excel Plugin"));
    return screen.getByLabelText("Server URL") as HTMLInputElement;
  }

  it("uses the configured public add-in address, not the browser address", async () => {
    setHost("cleo:3000", "http:");
    vi.stubEnv("VITE_PLUGIN_PUBLIC_URL", "https://cleo:3443");
    const input = await openExcelPluginServerUrl();
    expect(input.value).toBe("https://cleo:3443");
  });

  it("never falls back to the browser address when the setting is absent", async () => {
    setHost("cleo:3000", "http:");
    vi.stubEnv("VITE_PLUGIN_PUBLIC_URL", "");
    const input = await openExcelPluginServerUrl();
    expect(input.value).toBe("https://localhost:3443");
    expect(input.value).not.toContain("cleo:3000");
  });

  it("resolvePluginPublicUrl trims a configured value and defaults otherwise", async () => {
    vi.resetModules();
    const { resolvePluginPublicUrl } = await import("./EndpointsPanel");
    expect(resolvePluginPublicUrl(" https://analytics.example.com:3443 ")).toBe(
      "https://analytics.example.com:3443",
    );
    expect(resolvePluginPublicUrl(undefined)).toBe("https://localhost:3443");
    expect(resolvePluginPublicUrl("  ")).toBe("https://localhost:3443");
  });
});
