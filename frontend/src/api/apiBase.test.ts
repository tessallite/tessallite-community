import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("./systemDefaults", () => ({
  apiBaseOverrideFor: vi.fn(() => null),
  getSystemDefaults: vi.fn(() => ({ endpointDefaults: { gateway_jdbc_port: 5433 } })),
}));

import { apiBaseOverrideFor, getSystemDefaults } from "./systemDefaults";
import {
  modelServiceBaseUrl,
  publicAddinUrl,
  publicEdgeOrigin,
  publicGatewayHttpUrl,
  publicGatewayJdbcHost,
  publicGatewayJdbcPort,
  publicQueryRouterBaseUrl,
  queryRouterBaseUrl,
  optimizerBaseUrl,
  schedulerBaseUrl,
  agentServiceBaseUrl,
  toAbsolutePublicUrl,
} from "./apiBase";

const mockOverride = vi.mocked(apiBaseOverrideFor);

describe("apiBase URL resolution", () => {
  beforeEach(() => {
    mockOverride.mockReturnValue(null);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  describe("modelServiceBaseUrl", () => {
    it("returns empty string (same-origin) when no override or env", () => {
      expect(modelServiceBaseUrl()).toBe("");
    });

    it("returns operator override when configured", () => {
      mockOverride.mockReturnValue("https://model.example.com");
      expect(modelServiceBaseUrl()).toBe("https://model.example.com");
    });
  });

  describe("queryRouterBaseUrl", () => {
    it("returns /query-router relative path by default", () => {
      expect(queryRouterBaseUrl()).toBe("/query-router");
    });

    it("returns operator override when configured", () => {
      mockOverride.mockReturnValue("https://qr.example.com");
      expect(queryRouterBaseUrl()).toBe("https://qr.example.com");
    });
  });

  describe("optimizerBaseUrl", () => {
    it("returns /optimizer relative path by default", () => {
      expect(optimizerBaseUrl()).toBe("/optimizer");
    });

    it("returns operator override when configured", () => {
      mockOverride.mockReturnValue("https://opt.example.com");
      expect(optimizerBaseUrl()).toBe("https://opt.example.com");
    });
  });

  describe("schedulerBaseUrl", () => {
    it("returns /scheduler relative path by default", () => {
      expect(schedulerBaseUrl()).toBe("/scheduler");
    });
  });

  describe("agentServiceBaseUrl", () => {
    it("returns /agent relative path by default", () => {
      expect(agentServiceBaseUrl()).toBe("/agent");
    });
  });

  it("override always wins over env var and relative path", () => {
    mockOverride.mockReturnValue("https://override.example.com");
    expect(queryRouterBaseUrl()).toBe("https://override.example.com");
    expect(optimizerBaseUrl()).toBe("https://override.example.com");
    expect(schedulerBaseUrl()).toBe("https://override.example.com");
  });

  describe("publicQueryRouterBaseUrl", () => {
    it("resolves the public Edge /query-router path from the given origin", () => {
      vi.stubEnv("VITE_QUERY_ROUTER_URL", "");
      expect(publicQueryRouterBaseUrl(undefined, "http://cleo:3000")).toBe(
        "http://cleo:3000/query-router",
      );
      expect(publicQueryRouterBaseUrl("   ", "https://app.example.com:8443/")).toBe(
        "https://app.example.com:8443/query-router",
      );
    });

    it("uses the configured public Edge address and never the browser's address", () => {
      vi.stubGlobal("window", {
        location: { origin: "http://localhost:3000", hostname: "localhost", protocol: "http:", port: "3000" },
      });
      vi.stubEnv("VITE_QUERY_ROUTER_URL", "");

      vi.stubEnv("VITE_MODEL_SERVICE_URL", "http://cleo:3000/");
      expect(publicEdgeOrigin()).toBe("http://cleo:3000");
      expect(publicQueryRouterBaseUrl()).toBe("http://cleo:3000/query-router");

      vi.stubEnv("VITE_MODEL_SERVICE_URL", "https://analytics.example.com:8443");
      expect(publicQueryRouterBaseUrl()).toBe("https://analytics.example.com:8443/query-router");
      expect(publicQueryRouterBaseUrl("https://custom.example.com/router")).toBe(
        "https://custom.example.com/router",
      );

      vi.stubEnv("VITE_MODEL_SERVICE_URL", "  ");
      expect(publicEdgeOrigin()).toBeNull();
      expect(publicQueryRouterBaseUrl()).toBeNull();
      // An absolute address needs no Edge origin.
      expect(publicQueryRouterBaseUrl("https://custom.example.com/router")).toBe(
        "https://custom.example.com/router",
      );

      vi.stubEnv("VITE_MODEL_SERVICE_URL", "/relative");
      expect(publicEdgeOrigin()).toBeNull();
    });

    it("uses VITE_QUERY_ROUTER_URL when configured and ignores whitespace-only values", () => {
      vi.stubEnv("VITE_QUERY_ROUTER_URL", "https://cloud.example.com/query-router/");
      expect(publicQueryRouterBaseUrl(undefined, "https://cloud.example.com")).toBe(
        "https://cloud.example.com/query-router",
      );

      vi.stubEnv("VITE_QUERY_ROUTER_URL", "   ");
      expect(publicQueryRouterBaseUrl(undefined, "http://localhost:3000")).toBe(
        "http://localhost:3000/query-router",
      );
    });

    it("prefers operator override over build env and resolves relative overrides against origin", () => {
      vi.stubEnv("VITE_QUERY_ROUTER_URL", "https://build.example.com/query-router");
      mockOverride.mockReturnValue("/custom-router/");
      expect(publicQueryRouterBaseUrl(undefined, "https://edge.example.com")).toBe(
        "https://edge.example.com/custom-router",
      );
    });

    it("prefers an explicit user override over operator and build settings", () => {
      vi.stubEnv("VITE_QUERY_ROUTER_URL", "https://build.example.com/query-router");
      mockOverride.mockReturnValue("https://operator.example.com/query-router");
      expect(
        publicQueryRouterBaseUrl(" https://custom.example.com/api/v1/ ", "https://edge.example.com"),
      ).toBe("https://custom.example.com/api/v1");
    });

    it("normalizes relative paths and returns null for a relative path without an origin", () => {
      expect(toAbsolutePublicUrl("/query-router/", "http://localhost:3000/")).toBe(
        "http://localhost:3000/query-router",
      );
      expect(toAbsolutePublicUrl("query-router", "http://localhost:3000")).toBe(
        "http://localhost:3000/query-router",
      );
      expect(toAbsolutePublicUrl("/query-router", null)).toBeNull();
      expect(toAbsolutePublicUrl("https://qr.example.com/", null)).toBe("https://qr.example.com");
    });
  });

  it("resolves the installed public addresses in a generic frontend build", () => {
    for (const name of ["VITE_MODEL_SERVICE_URL", "VITE_QUERY_ROUTER_URL", "VITE_GATEWAY_URL",
      "VITE_GATEWAY_JDBC_HOST", "VITE_GATEWAY_JDBC_PORT", "VITE_PLUGIN_PUBLIC_URL"]) {
      vi.stubEnv(name, "");
    }
    vi.stubGlobal("tessallitePublicEndpoints", {
      edge: "https://analytics.example.com:8443",
      xmla: "http://bi.example.com:18080",
      jdbcHost: "bi.example.com",
      jdbcPort: "15433",
      addin: "https://office.example.com:13443",
    });
    expect(publicEdgeOrigin()).toBe("https://analytics.example.com:8443");
    expect(publicQueryRouterBaseUrl()).toBe("https://analytics.example.com:8443/query-router");
    expect(publicQueryRouterBaseUrl("https://override.example.com/router")).toBe("https://override.example.com/router");
    expect(publicGatewayHttpUrl()).toBe("http://bi.example.com:18080");
    expect(publicGatewayJdbcHost()).toBe("bi.example.com");
    expect(publicGatewayJdbcPort()).toBe("15433");
    expect(publicAddinUrl()).toBe("https://office.example.com:13443");
  });

  describe("public gateway addresses", () => {
    it("come from configuration only and are null when unconfigured", () => {
      vi.stubGlobal("window", {
        location: { origin: "http://localhost:3000", hostname: "localhost", protocol: "http:", port: "3000" },
      });
      vi.stubEnv("VITE_GATEWAY_URL", "");
      vi.stubEnv("VITE_GATEWAY_JDBC_HOST", "  ");
      expect(publicGatewayHttpUrl()).toBeNull();
      expect(publicGatewayJdbcHost()).toBeNull();

      vi.stubEnv("VITE_GATEWAY_URL", "https://gw.example.com:8080/");
      vi.stubEnv("VITE_GATEWAY_JDBC_HOST", " gw.example.com ");
      expect(publicGatewayHttpUrl()).toBe("https://gw.example.com:8080");
      expect(publicGatewayJdbcHost()).toBe("gw.example.com");
    });

    it("default the JDBC port to the gateway's system default when unconfigured", () => {
      vi.stubEnv("VITE_GATEWAY_JDBC_PORT", "");
      vi.mocked(getSystemDefaults).mockReturnValueOnce(null);
      expect(publicGatewayJdbcPort()).toBe("");
      expect(publicGatewayJdbcPort()).toBe("5433");
      vi.stubEnv("VITE_GATEWAY_JDBC_PORT", "15433");
      expect(publicGatewayJdbcPort()).toBe("15433");
    });
  });
});
