// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import response from "./browserDefaults.fixture.json";

const get = vi.hoisted(() => vi.fn());
vi.mock("./client", () => ({ default: { get } }));

describe("browser defaults", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.resetModules();
    get.mockReset();
  });

  it("uses the service on first login and keeps its last complete response across reloads", async () => {
    const defaults = await import("./systemDefaults");
    localStorage.setItem("tess.systemDefaults.v2", JSON.stringify({
      apiBaseOverrides: { query_router: "https://obsolete.example.com" },
    }));
    expect(defaults.getSystemDefaults()).toBeNull();
    expect(defaults.defaultModelNameFor("custom")).toBe("");
    expect(defaults.apiBaseOverrideFor("query_router")).toBeNull();
    get.mockResolvedValueOnce({ data: {
      ...response,
      endpointDefaults: { gateway_http_port: 9812, gateway_jdbc_port: 5434 },
      apiBaseOverrides: { query_router: " /router ", model_service: " " },
    } });
    await defaults.refreshSystemDefaults();
    expect(defaults.defaultModelNameFor("custom")).toBe("alpha");
    expect(defaults.defaultModelNameFor("unknown")).toBe("");
    expect(defaults.apiBaseOverrideFor("model_service")).toBeNull();
    vi.resetModules();
    const reloaded = await import("./systemDefaults");
    get.mockRejectedValueOnce(new Error("offline"));
    await reloaded.refreshSystemDefaults();
    expect(reloaded.apiBaseOverrideFor("query_router")).toBe("/router");
    expect(reloaded.getSystemDefaults()?.endpointDefaults.gateway_http_port).toBe(9812);
    const unauthorized = { isAxiosError: true, response: { status: 401 } };
    get.mockRejectedValueOnce(unauthorized);
    await expect(reloaded.refreshSystemDefaults()).rejects.toBe(unauthorized);
    get.mockResolvedValueOnce({ data: response });
    await reloaded.refreshSystemDefaults();
    expect(reloaded.apiBaseOverrideFor("query_router")).toBeNull();
  });

  it("rejects incomplete or cancelled responses instead of removing pivot bounds", async () => {
    const defaults = await import("./systemDefaults");
    get.mockResolvedValueOnce({ data: { ...response, pivotMaxCells: 0 } });
    await defaults.refreshSystemDefaults();
    expect(defaults.getSystemDefaults()).toBeNull();
    const controller = new AbortController();
    get.mockResolvedValueOnce({ data: response });
    const pending = defaults.refreshSystemDefaults(controller.signal);
    controller.abort();
    await pending;
    expect(defaults.getSystemDefaults()).toBeNull();
  });
});
