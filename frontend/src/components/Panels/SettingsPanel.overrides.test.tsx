/**
 * Preferences endpoint fields default to the deployment's configured public
 * addresses (tessallite/.env), never to the browser's own address, and saving
 * stores only values that differ from that default, so a saved form never
 * shadows the configured address in the Endpoints panel.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => false }));
vi.mock("../Settings/ModelConfigurationPanel", () => ({ default: () => null }));
vi.mock("../Settings/ModelLLMFunctions", () => ({ default: () => null }));
vi.mock("../Settings/SLAConfigPanel", () => ({ SLAConfigPanel: () => null }));
vi.mock("./SolidatusIntegrationPanel", () => ({ SolidatusIntegrationPanel: () => null }));
vi.mock("./CollibraIntegrationPanel", () => ({ CollibraIntegrationPanel: () => null }));
vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));

const GATEWAY_KEY = "builder.settings.gatewayHttpUrl";
const QUERY_ROUTER_KEY = "builder.settings.queryRouterUrl";
const originalLocation = window.location;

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

async function renderPreferences() {
  vi.resetModules();
  const { default: SettingsPanel } = await import("./SettingsPanel");
  return render(<SettingsPanel projectId="p-1" modelId="m-1" />);
}

beforeEach(() => {
  localStorage.clear();
  vi.stubEnv("VITE_GATEWAY_URL", "https://Alex:8080");
});

afterEach(() => {
  vi.unstubAllEnvs();
  localStorage.clear();
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
});

describe("SettingsPanel preferences endpoint defaults", () => {
  it("shows the configured gateway address and does not persist it as an override", async () => {
    await renderPreferences();
    expect(screen.getByDisplayValue("https://Alex:8080")).toBeInTheDocument();

    fireEvent.click(screen.getByText("common.save"));

    expect(localStorage.getItem(GATEWAY_KEY)).toBeNull();
  });

  it("persists a gateway address the user actually changed", async () => {
    await renderPreferences();
    fireEvent.change(screen.getByDisplayValue("https://Alex:8080"), {
      target: { value: "https://gw.example.com:8443" },
    });

    fireEvent.click(screen.getByText("common.save"));

    expect(localStorage.getItem(GATEWAY_KEY)).toBe("https://gw.example.com:8443");
  });

  it("leaves unconfigured addresses empty instead of using the browser's address, and saves only explicit changes", async () => {
    setOrigin("http://cleo:3000");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "");
    vi.stubEnv("VITE_GATEWAY_URL", "");
    vi.stubEnv("VITE_GATEWAY_JDBC_HOST", "");
    await renderPreferences();

    expect(screen.queryByDisplayValue(/cleo/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("settings.queryRouterUrl")).toHaveValue("");
    expect(screen.getByLabelText("settings.gatewayHttpUrl")).toHaveValue("");
    expect(screen.getByLabelText("settings.gatewayJdbcHost")).toHaveValue("");

    fireEvent.click(screen.getByText("common.save"));
    expect(localStorage.getItem(QUERY_ROUTER_KEY)).toBeNull();
    expect(localStorage.getItem(GATEWAY_KEY)).toBeNull();

    fireEvent.change(screen.getByLabelText("settings.queryRouterUrl"), {
      target: { value: "https://router.example.com/query-router" },
    });
    fireEvent.click(screen.getByText("common.save"));
    expect(localStorage.getItem(QUERY_ROUTER_KEY)).toBe(
      "https://router.example.com/query-router",
    );
  });

  it("defaults the Query Router URL to the configured public Edge address, not the browser origin", async () => {
    setOrigin("http://localhost:3000");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
    vi.stubEnv("VITE_MODEL_SERVICE_URL", "https://analytics.example.com:8443/");
    await renderPreferences();

    expect(
      screen.getByDisplayValue("https://analytics.example.com:8443/query-router"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText("common.save"));
    expect(localStorage.getItem(QUERY_ROUTER_KEY)).toBeNull();
  });

  it("uses configured VITE_QUERY_ROUTER_URL as the default without writing an override", async () => {
    setOrigin("https://app.example.com");
    vi.stubEnv("VITE_QUERY_ROUTER_URL", "https://edge.example.com/query-router");
    await renderPreferences();

    expect(
      screen.getByDisplayValue("https://edge.example.com/query-router"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("common.save"));
    expect(localStorage.getItem(QUERY_ROUTER_KEY)).toBeNull();
  });
});
