// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createSecondaryApi, auditApi, systemAuditApi, logsApi, ssoApi, buildPivotViewConfig, isNonContentModelWrite, parsePivotSort, parsePivotViewSortConfig } from "./client";
import axios, { type AxiosRequestConfig, type InternalAxiosRequestConfig } from "axios";
import * as systemDefaults from "./systemDefaults";
import { queryRouterBaseUrl } from "./apiBase";
import { clearSession } from "./auth";
import { getCsrfToken } from "./csrf";
import { agentApi } from "./agentApi";
import { useModelEditorStore } from "../store/useModelEditorStore";
import { fieldCompatibilityApi, optimizerApiClient, queryRouterApiClient, tableAttributesApi, hierarchiesApi, measuresApi, dimensionsApi, kpisApi, namedSetsApi, namedQueriesApi, scratchpadApi, glossaryApi, schedulerApiClient } from "./client";

beforeEach(() => {
  // Each adapter controls the complete cookie jar for its simulated responses.
  Object.defineProperty(document, "cookie", { configurable: true, writable: true, value: "" });
});

afterEach(() => {
  Reflect.deleteProperty(document, "cookie");
});

it("retains truncation warnings and sends the selected model to its own history", async () => {
  const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({
    data: new Blob(), headers: { "x-tessallite-export-truncated": "true" },
  });
  try {
    for (const download of [auditApi.exportCsv(), systemAuditApi.exportCsv(), logsApi.exportCsv("p")]) {
      expect((await download).truncated).toBe(true);
    }
    await optimizerApiClient.getRuns("model-a");
    const configs = request.mock.calls.map(([config]) => config as AxiosRequestConfig);
    expect(configs[0].url).toContain("/admin/audit-events/export");
    expect(configs[1].url).toContain("/admin/system-audit-events/export");
    expect(configs[3].params).toEqual({ model_id: "model-a" });
  } finally {
    request.mockRestore();
  }
});

it("waits for the accepted rebuild and returns its terminal failures", async () => {
  vi.useFakeTimers();
  const result = { rebuilt: 1, failures: [{ id: "a", name: "Sales", blocked: true, reason: "Upstream" }] };
  const pending = async (config: string | AxiosRequestConfig) => ({
    status: 202, headers: { etag: `"${(typeof config === "string" ? config : config.url)?.split("/").pop()}"`, "retry-after": "2" },
  });
  const request = vi.spyOn(axios.Axios.prototype, "request")
    .mockImplementationOnce(pending).mockImplementationOnce(pending)
    .mockResolvedValueOnce({ status: 200, data: result });
  try {
    const rebuild = schedulerApiClient.refreshAll("project", "model");
    await vi.advanceTimersByTimeAsync(4000);
    expect(await rebuild).toEqual(result);
    const calls = request.mock.calls.map(([config]) => config as AxiosRequestConfig);
    const url = calls[0].url;
    expect(url).toMatch(/^\/api\/v1\/scheduler\/refresh-batches\/[^/]+$/);
    expect(calls.map((call) => [call.method, call.url])).toEqual([
      ["post", url], ["get", url], ["get", url],
    ]);
    expect(calls[2].params).toEqual({ project_id: "project", model_id: "model" });
  } finally {
    request.mockRestore();
    vi.useRealTimers();
  }
});

it("refuses an older scheduler without falling back to a refresh command", async () => {
  const request = vi.spyOn(axios.Axios.prototype, "request")
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 404 } });
  try {
    await expect(schedulerApiClient.refreshAll("project", "model")).rejects.toThrow(/refresh history/);
    expect(request).toHaveBeenCalledTimes(1);
  } finally {
    request.mockRestore();
  }
});

it("sends the selected project and model as scheduler ledger entitlement context", async () => {
  const result = { jobs: [] };
  const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: result });
  try {
    expect(await schedulerApiClient.jobs("project-a", "model-a")).toEqual(result);
    const config = request.mock.calls[0][0] as AxiosRequestConfig;
    expect(config.url).toBe("/api/v1/scheduler/jobs");
    expect(config.params).toEqual({ project_id: "project-a", model_id: "model-a" });
  } finally {
    request.mockRestore();
  }
});

describe("client CSRF and auth helpers", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
  });

  describe("getCsrfToken extraction", () => {
    it("extracts csrf_token from cookies", () => {
      document.cookie = "other=abc; csrf_token=test-csrf-value; session=xyz";
      expect(getCsrfToken()).toBe("test-csrf-value");
    });

    it("returns undefined when no csrf_token cookie", () => {
      document.cookie = "other=abc; session=xyz";
      expect(getCsrfToken()).toBeUndefined();
    });

    it("handles single cookie", () => {
      document.cookie = "csrf_token=only-one";
      expect(getCsrfToken()).toBe("only-one");
    });
  });

  // F-026-11: layout-only and status-only bare-model PATCHes are NOT content
  // edits and must not mark the model dirty (which would block Deploy and
  // force a pointless version). Content writes still mark dirty.
  describe("isNonContentModelWrite (F-026-11)", () => {
    it("classifies a layout-only bare-model PATCH as non-content", () => {
      expect(
        isNonContentModelWrite("PATCH", false, JSON.stringify({ canvas_layout: { tables: {} } })),
      ).toBe(true);
      // The canvas's own save sends only the entries it changed.
      expect(
        isNonContentModelWrite("PATCH", false, JSON.stringify({ canvas_layout_changes: { tables: { t1: { x: 1, y: 2 } } } })),
      ).toBe(true);
    });

    it("classifies a status-only bare-model PATCH as non-content", () => {
      expect(isNonContentModelWrite("PATCH", false, JSON.stringify({ status: "disabled" }))).toBe(true);
    });

    it("treats a PATCH that also touches content (display_name) as content", () => {
      expect(
        isNonContentModelWrite("PATCH", false, JSON.stringify({ status: "active", display_name: "X" })),
      ).toBe(false);
    });

    it("treats any sub-resource write as content even with a layout-shaped body", () => {
      // hasSubResourcePath true -> always content.
      expect(isNonContentModelWrite("PATCH", true, JSON.stringify({ canvas_layout: {} }))).toBe(false);
    });

    it("treats a non-PATCH write (POST) as content", () => {
      expect(isNonContentModelWrite("POST", false, JSON.stringify({ canvas_layout: {} }))).toBe(false);
    });

    it("treats an empty / unparseable body as content (safe default)", () => {
      expect(isNonContentModelWrite("PATCH", false, "{}")).toBe(false);
      expect(isNonContentModelWrite("PATCH", false, "not json")).toBe(false);
      expect(isNonContentModelWrite("PATCH", false, undefined)).toBe(false);
    });
  });
});

describe("saved pivot sort config (Bug-8069)", () => {
  it("round-trips a descending repeated-measure exact-column sort across save, load, and reopen", () => {
    const sort = {
      measure: { measureId: "revenue", aggregation: "AVG", occurrence: 1 },
      target: { kind: "column" as const, columnKey: ["2026", "Q1"], keyFormat: "typed" as const },
      direction: "desc" as const,
    };
    const config = buildPivotViewConfig({ measureSelections: [] }, sort);
    const reopened = JSON.parse(JSON.stringify(config));
    expect(parsePivotViewSortConfig(reopened)).toEqual({ sort, issue: null });
  });

  it("round-trips an ascending grand-total sort", () => {
    const sort = {
      measure: { measureId: "profit", aggregation: "SUM", occurrence: 0 },
      target: { kind: "grand" as const },
      direction: "asc" as const,
    };
    expect(parsePivotViewSortConfig(buildPivotViewConfig({}, sort))).toEqual({ sort, issue: null });
  });

  it("rejects malformed descriptors and unsupported saved-view versions", () => {
    const sort = {
      measure: { measureId: "profit", aggregation: "SUM", occurrence: 0 },
      target: { kind: "grand" as const },
      direction: "asc" as const,
    };
    expect(parsePivotSort({ ...sort, direction: "sideways" })).toBeNull();
    expect(parsePivotSort({ ...sort, measure: { ...sort.measure, occurrence: -1 } })).toBeNull();
    expect(parsePivotSort({ ...sort, target: { kind: "column", columnKey: ["ok", 2] } })).toBeNull();
    expect(parsePivotViewSortConfig({ configVersion: 2, sort: { ...sort, direction: "sideways" } }))
      .toEqual({ sort: null, issue: "invalid-sort" });
    expect(parsePivotViewSortConfig({ configVersion: 4, sort }))
      .toEqual({ sort: null, issue: "unsupported-version" });
    expect(parsePivotViewSortConfig({ sort }))
      .toEqual({ sort: null, issue: "unsupported-version" });
  });

  it("keeps legacy no-sort configs quiet", () => {
    expect(parsePivotViewSortConfig({ measureSelections: [] }))
      .toEqual({ sort: null, issue: null });
  });
});

describe("governed field/group scope transport", () => {
  it("forwards the same home and per-model choices on query and discovery requests", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: {} });
    try {
      const scope = { personaId: "persona", factGroupId: "group", modelPersonas: { foreign: "fp" }, modelFactGroups: { foreign: "fg" } };
      const body = { model_id: "model", raw_query: "SELECT 1", fact_group_id: scope.factGroupId,
        model_fact_groups: scope.modelFactGroups, model_personas: scope.modelPersonas };
      await queryRouterApiClient.validate(body, scope.personaId);
      await queryRouterApiClient.explain(body, scope.personaId);
      await queryRouterApiClient.execute(body, scope.personaId);
      await queryRouterApiClient.discoverMembers("model", "dimension", scope, 50, "Cust");
      for (const call of request.mock.calls) {
        const config = call[0] as AxiosRequestConfig;
        expect(config.data).toMatchObject({ model_id: "model", persona_id: "persona", fact_group_id: "group",
          model_personas: { foreign: "fp" }, model_fact_groups: { foreign: "fg" } });
      }
      expect(request.mock.lastCall?.[0]).toMatchObject({
        url: "/api/v1/discover/members", data: { dimension_name: "dimension", limit: 50, search: "Cust" },
      });
    } finally { request.mockRestore(); }
  });

  it("uses the existing bridge with version/context on surface, compatibility and raw inspection", async () => {
    const verdict = { targets: [{ kind: "column", id: "c", status: "unknown" }] };
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: verdict });
    try {
      const scope = { personaId: "p", factGroupId: "g", deployedVersionId: "v", modelPersonas: { foreign: "fp" }, modelFactGroups: { foreign: "fg" } };
      const abort = new AbortController();
      expect(await fieldCompatibilityApi.surface("project", "model", scope, abort.signal)).toBe(verdict);
      await fieldCompatibilityApi.get("project", "model", { ...scope, measureIds: ["m"] });
      await tableAttributesApi.list("project", "model", "table", scope);
      for (const call of request.mock.calls) {
        const params = (call[0] as AxiosRequestConfig).params as URLSearchParams;
        expect(Object.fromEntries(params)).toMatchObject({ persona_id: "p", fact_group_id: "g",
          expected_deployed_version_id: "v", model_persona: "foreign:fp", model_fact_group: "foreign:fg" });
      }
      expect((request.mock.calls[0][0] as AxiosRequestConfig).signal).toBe(abort.signal);
      // The field ids of a large model do not fit in a web address (Bug-19523).
      expect(request.mock.calls[1][0]).toMatchObject({ method: "post", data: { measure_ids: ["m"] } });
    } finally { request.mockRestore(); }
  });
});

describe("KPI historical-definition request", () => {
  it("forwards current scope on non-mutating qualification and restore, without persisting it", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({data: {}});
    const scope = {personaId: "p", factGroupId: "g", deployedVersionId: "v",
      modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}};
    try {
      await kpisApi.revert("project", "model", "kpi", 3, {...scope, validateOnly: true});
      await kpisApi.revert("project", "model", "kpi", 3, scope);
      await kpisApi.revert("project", "model", "kpi", 3);
      const [qualification, restore, ordinary] = request.mock.calls.map(([raw]) => raw as AxiosRequestConfig);
      expect(Object.fromEntries(qualification.params)).toMatchObject({persona_id: "p", fact_group_id: "g",
        expected_deployed_version_id: "v", model_persona: "other:op", model_fact_group: "other:og",
        validate_only: "true"});
      expect(Object.fromEntries(restore.params)).toMatchObject({persona_id: "p", fact_group_id: "g",
        expected_deployed_version_id: "v"});
      expect(restore.params.has("validate_only")).toBe(false);
      expect(qualification.data).toBeUndefined();
      expect(restore.data).toBeUndefined();
      expect(ordinary.params).toBeUndefined();
    } finally {request.mockRestore();}
  });
});

describe("direct scoped bridge requests", () => {
  it("carries current home/foreign/version context on actual metadata, preview and KPI calls", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: [], headers: {} });
    const { signal } = new AbortController();
    const scope = { personaId: "p", factGroupId: "g", deployedVersionId: "v", principalKey: "private-cache-key",
      modelPersonas: { other: "op" }, modelFactGroups: { other: "og" } };
    try {
      await hierarchiesApi.list("project", "model", scope);
      await hierarchiesApi.listWithLevels("project", "model", scope);
      await hierarchiesApi.get("project", "model", "h", scope);
      await hierarchiesApi.listLevels("project", "model", "h", scope);
      await hierarchiesApi.preview("project", "model", "h", {
        expand_level: 2, include_key_path: true, include_level_counts: false,
      }, scope, signal);
      await measuresApi.list("project", "model", undefined, scope);
      await measuresApi.listAvailableVariants("project", "model", "measure", "h", scope);
      await measuresApi.getDrillThroughSet("project", "model", "measure", scope);
      await dimensionsApi.list("project", "model", undefined, scope);
      await kpisApi.list("project", "model", "p", true, scope);
      await kpisApi.evaluate("project", "model", "k", true, scope);
      request.mockResolvedValueOnce({ data: { results: [] }, headers: {} });
      await kpisApi.evaluateBatch("project", "model", { kpi_ids: ["k"] }, "p", scope);
      await kpisApi.evaluateAdhoc("project", "model", { expression: "measure(x)" } as any, scope);
      await kpisApi.getTrendSeries("project", "model", "k", scope);
      await namedSetsApi.list("project", "model", true, scope);
      await namedSetsApi.preview("project", "model", "ns", scope);
      await namedSetsApi.previewByDefinition("project", "model", { builder_definition: { type: "topN" } } as any, scope);
      await namedSetsApi.validate("project", "model", { expression: "test" }, scope);
      await namedQueriesApi.list("project", "model", scope);
      await namedQueriesApi.get("project", "model", "nq", scope);
      await namedQueriesApi.validate("project", "model", { definition_sql: "SELECT x FROM model" }, scope);
      await queryRouterApiClient.namedObjects("model", scope);
      const preview = request.mock.calls.map(([raw]) => raw as AxiosRequestConfig)
        .find(({ url }) => url?.includes("/hierarchies/h/preview"));
      expect(preview?.signal).toBe(signal);
      expect(Object.fromEntries(new URL("http://test" + preview?.url).searchParams)).toMatchObject({
        expand_level: "2", include_key_path: "true", include_level_counts: "false",
      });
      for (const [raw] of request.mock.calls) {
        const config = raw as AxiosRequestConfig;
        const params = config.params instanceof URLSearchParams ? config.params : new URL("http://test" + config.url).searchParams;
        expect(Object.fromEntries(params)).toMatchObject({ persona_id: "p", fact_group_id: "g",
          expected_deployed_version_id: "v", model_persona: "other:op", model_fact_group: "other:og" });
        expect(params.has("principalKey")).toBe(false);
      }
    } finally { request.mockRestore(); }
  });
  it("forwards drill scope without replacing recorded history", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: {} });
    try {
      const body = { persona_id: "p", fact_group_id: "g", model_fact_groups: { other: "og" }, model_personas: { other: "op" }, cursor: "old" };
      await queryRouterApiClient.drillThrough("measure", body);
      await queryRouterApiClient.drillOptions("measure", body);
      for (const [raw] of request.mock.calls) expect((raw as AxiosRequestConfig).data).toEqual(body);
    } finally { request.mockRestore(); }
  });
});

describe("scratchpad current scope transport", () => {
  it("forwards home, foreign and deployment choices without persisting them in expressions", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({data: {}});
    const scope = {personaId: "p", factGroupId: "g", deployedVersionId: "v",
      modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}};
    const draft = {name: "margin", expression: "SUM(amount)", data_type: "numeric"};
    try {
      await scratchpadApi.create("project", "model", draft, scope);
      await scratchpadApi.update("project", "model", "scratch", draft, scope);
      for (const [config] of request.mock.calls) {
        expect((config as AxiosRequestConfig).data).toEqual(draft);
        expect(Object.fromEntries((config as AxiosRequestConfig).params as URLSearchParams)).toEqual({
          persona_id: "p", fact_group_id: "g", expected_deployed_version_id: "v",
          model_persona: "other:op", model_fact_group: "other:og",
        });
      }
      request.mockClear();
      await scratchpadApi.create("project", "model", draft);
      await scratchpadApi.update("project", "model", "scratch", draft);
      for (const [config] of request.mock.calls) expect((config as AxiosRequestConfig).params).toBeUndefined();
    } finally { request.mockRestore(); }
  });
});
describe("glossary working scope transport", () => {
  it("forwards complete scope and explicit bulk populations without persisting context", async () => {
    const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({data: {}});
    const scope = {personaId: "p", factGroupId: "g", deployedVersionId: "v",
      modelPersonas: {other: "op"}, modelFactGroups: {other: "og"}};
    const draft = {term: "Country", definition: "Description", target_type: "dimension" as const,
      target_id: "d", attachments: [{target_type: "dimension" as const, target_id: "d"},
        {target_type: "column" as const, target_id: "c"}]};
    try {
      await glossaryApi.create("project", "model", draft, scope);
      await glossaryApi.update("project", "model", "e", {definition: "New"}, scope);
      await glossaryApi.approve("project", "model", "e", scope);
      await glossaryApi.reject("project", "model", "e", scope);
      await glossaryApi.delete("project", "model", "e", scope);
      await glossaryApi.approveBulk("project", "model", scope, ["e", "f"]);
      await glossaryApi.deleteBulk("project", "model", "non_manual", scope, ["e", "f"]);
      for (const [config] of request.mock.calls) {
        expect(Object.fromEntries((config as AxiosRequestConfig).params)).toMatchObject({
          persona_id: "p", fact_group_id: "g", expected_deployed_version_id: "v",
          model_persona: "other:op", model_fact_group: "other:og",
        });
      }
      expect((request.mock.calls[0][0] as AxiosRequestConfig).data).toEqual(draft);
      expect((request.mock.calls[5][0] as AxiosRequestConfig).params.getAll("entry_id")).toEqual(["e", "f"]);
      expect((request.mock.calls[6][0] as AxiosRequestConfig).data).toEqual({scope: "non_manual", entry_ids: ["e", "f"]});
      request.mockClear();
      await glossaryApi.list("project", "model", "approved", {scope});
      await glossaryApi.list("project", "model", undefined, {draft: true});
      expect(Object.fromEntries((request.mock.calls[0][0] as AxiosRequestConfig).params)).toEqual({
        status_filter: "approved", persona_id: "p", fact_group_id: "g", expected_deployed_version_id: "v",
        model_persona: "other:op", model_fact_group: "other:og",
      });
      expect((request.mock.calls[1][0] as AxiosRequestConfig).params).toEqual({draft: true});
      request.mockClear();
      await glossaryApi.approveBulk("project", "model");
      await glossaryApi.deleteBulk("project", "model", "all");
      await glossaryApi.create("project", "model", draft);
      for (const [config] of request.mock.calls) expect((config as AxiosRequestConfig).params).toBeUndefined();
    } finally {request.mockRestore();}
  });
});

describe("session responses", () => {
  it("distinguishes a missing agent from an empty response or service failure", async () => {
    const transport = vi.spyOn(axios.Axios.prototype, "request");
    try {
      transport.mockRejectedValueOnce({ response: { status: 404 } })
        .mockResolvedValueOnce({ data: null })
        .mockRejectedValueOnce({ response: { status: 500 } });
      await expect(agentApi.getConfig("project")).resolves.toBeNull();
      await expect(agentApi.getConfig("project")).rejects.toBeInstanceOf(TypeError);
      await expect(agentApi.getConfig("project")).rejects.toMatchObject({ response: { status: 500 } });
    } finally {
      transport.mockRestore();
    }
  });

  describe.each([
    ["optimizer", () => optimizerApiClient.getRuns("model")],
    ["scheduler", () => schedulerApiClient.jobs("project", "model")],
    ["query router", () => queryRouterApiClient.namedObjects("model")],
    ["agent", () => agentApi.getConfig("project")],
  ] as const)("%s", (service, read) => {
    it.each([200, 401, 403, 422])("cancels a delayed %i response after another tab changes sign-in", async (status) => {
      const expired = vi.fn();
      window.addEventListener("tessallite:session-expired", expired);
      const request = axios.Axios.prototype.request;
      const release = Promise.withResolvers<void>();
      const originalCookie = document.cookie;
      document.cookie = "browser_csrf_token=original";
      const transport = vi.spyOn(axios.Axios.prototype, "request").mockImplementation(function (
        this: InstanceType<typeof axios.Axios>,
        options: AxiosRequestConfig,
      ) {
        return request.call(this, {
          ...options,
          async adapter(config) {
            if (config.url?.endsWith("/logout/session")) {
              return { data: {}, status: 204, statusText: "", headers: {}, config };
            }
            const original = config.headers.get("X-CSRF-Token") === "original";
            if (original) await release.promise;
            const data = {
              detail: original ? "previous account" : "current account",
              ...(service === "agent" && status === 200 ? { enabled: true } : {}),
            };
            const response = { data, status, statusText: String(status), headers: {}, config };
            if (status !== 200) {
              throw new axios.AxiosError(String(status), "ERR_BAD_REQUEST", config, null, response);
            }
            return response;
          },
        });
      });
      try {
        const canceled = expect(read()).rejects.toBeInstanceOf(axios.CanceledError);
        document.cookie = "browser_csrf_token=replacement";
        const current = read();
        if (status === 200) {
          await expect(current).resolves.toEqual({
            detail: "current account", ...(service === "agent" ? { enabled: true } : {}),
          });
        } else {
          await expect(current).rejects.toMatchObject({ response: { status, data: { detail: "current account" } } });
        }
        release.resolve();
        await canceled;
        expect(expired).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
      } finally {
        window.removeEventListener("tessallite:session-expired", expired);
        release.resolve();
        transport.mockRestore();
        document.cookie = originalCookie;
      }
    });
  });

  it.each([
    ["defaults", 401, "browser_csrf_token=replacement"],
    ["read", 200, "browser_csrf_token=replacement"],
    ["read", 401, "browser_csrf_token=replacement"],
    ["read", 409, "browser_csrf_token=replacement"],
    ["read", 200, ""],
    ["read", 409, ""],
    ["read", 401, ""],
    ["editor write", 401, "browser_csrf_token=replacement"],
    ["editor write", 401, ""],
  ] as const)("drops a delayed %s with status %s once another tab changes the selected sign-in to '%s'", async (kind, status, laterCookie) => {
    const { default: api, waitForLogout } = await import("./client");
    const original = api.defaults.adapter;
    const originalCookie = document.cookie;
    const expired = vi.fn();
    const logouts: unknown[] = [];
    const release = Promise.withResolvers<void>();
    const requestStarted = Promise.withResolvers<void>();
    const writePath = "/api/v1/projects/project/models/expired-editor-model/measures/measure";
    if (kind === "editor write") {
      useModelEditorStore.getState().setModel({
        modelId: "expired-editor-model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null,
        draftRevision: 4,
      });
    }
    window.addEventListener("tessallite:session-expired", expired);
    document.cookie = "browser_csrf_token=original";
    api.defaults.adapter = async (config) => {
      const response = { data: {}, status: 200, statusText: "OK", headers: {}, config };
      if (config.url?.endsWith("/logout/session")) {
        logouts.push(JSON.parse(config.data));
        return { ...response, status: 204 };
      }
      if (config.url?.endsWith("/alerts") || config.url?.endsWith("/browser-defaults") || config.url === writePath) {
        requestStarted.resolve();
        await release.promise;
        if (status !== 200) {
          const data = { detail: { dependent_models: ["previous account's model"] } };
          throw new axios.AxiosError(String(status), "ERR_BAD_REQUEST", config, null, { ...response, status, data });
        }
        return { ...response, data: { account: "previous" } };
      }
      return response;
    };

    try {
      const originalRequest = kind === "defaults"
        ? systemDefaults.refreshSystemDefaults()
        : kind === "read" ? api.get("/api/v1/alerts") : api.patch(writePath, {});
      await requestStarted.promise;
      document.cookie = laterCookie;
      await api.get("/api/v1/auth/users/me");
      release.resolve();
      await expect(originalRequest).rejects.toBeInstanceOf(axios.CanceledError);
      await waitForLogout();
      // Only a sign-in whose cookie is gone, not one replaced by another, is
      // revoked, and only with its own proof.
      const revoked = status === 401 && !laterCookie;
      expect(logouts).toEqual(revoked ? [{ proof: "original" }] : []);
      expect(expired).toHaveBeenCalledTimes(revoked ? 1 : 0);
    } finally {
      release.resolve();
      await api.get("/api/v1/auth/users/me");
      api.defaults.adapter = original;
      document.cookie = originalCookie;
      window.removeEventListener("tessallite:session-expired", expired);
      if (kind === "editor write") useModelEditorStore.getState().clearModel();
    }
  });

  it("sends one logout for repeated 401s and again only after a session is valid", async () => {
    const { default: api } = await import("./client");
    let logouts = 0;
    const original = api.defaults.adapter;
    const originalCookie = document.cookie;
    document.cookie = "browser_csrf_token=session";
    api.defaults.adapter = async (config) => {
      const url = config.url ?? "";
      const isLogout = url.endsWith("/logout/session");
      if (isLogout) logouts++;
      const status = url.includes("/alerts") ? 401 : isLogout ? 204 : 200;
      const response = { data: {}, status, statusText: "", headers: {}, config };
      if (status === 401) throw new axios.AxiosError("401", "ERR_BAD_REQUEST", config, null, response);
      return response;
    };
    try {
      for (let i = 0; i < 3; i++) await api.get("/api/v1/alerts").catch(() => undefined);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(logouts).toBe(1);
      await api.get("/api/v1/auth/users/me");
      await api.get("/api/v1/alerts").catch(() => undefined);
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(logouts).toBe(2);
    } finally {
      api.defaults.adapter = original;
      document.cookie = originalCookie;
    }
  });
});

describe("session replacement", () => {
  it.each([
    ["csrf_token=legacy", ["sign-out", "status"]],
    ["legacy_logout_pending=1", ["status", "status"]],
  ])("holds sign-in while the previous session is pending (%s)", async (cookie, pendingRequests) => {
    const { default: api, authApi, LegacyLogoutPendingError, waitForLogout } = await import("./client");
    const original = api.defaults.adapter;
    const originalCookie = document.cookie;
    const requests: string[] = [];
    let expired = false;
    document.cookie = cookie;
    api.defaults.adapter = async (config) => {
      const url = config.url!;
      const response = { data: {}, status: 200, statusText: "OK", headers: {}, config };
      if (url.endsWith("/logout/session")) {
        requests.push(config.params.revoke ? "sign-out" : "status");
        document.cookie = expired ? "" : "legacy_logout_pending=1";
        return { ...response, status: expired ? 204 : 202 };
      }
      requests.push("sign-in");
      return response;
    };
    const credentials = { tenant_id: "tenant", email: "viewer@example.com", password: "fixture" };

    try {
      await expect(waitForLogout()).rejects.toBeInstanceOf(LegacyLogoutPendingError);
      await expect(authApi.login(credentials)).rejects.toBeInstanceOf(LegacyLogoutPendingError);
      expect(requests).toEqual(pendingRequests);
      expired = true;
      await authApi.login(credentials);
      expect(requests).toEqual([...pendingRequests, "status", "sign-in"]);
    } finally {
      expired = true;
      document.cookie = "";
      await waitForLogout();
      api.defaults.adapter = original;
      document.cookie = originalCookie;
    }
  });

  it.each([
    ["logout", "/api/v1/auth/logout/session"],
    ["logoutAll", "/api/v1/auth/logout/all"],
  ] as const)("holds sign-in until the server confirms revocation (%s)", async (signOut, signOutUrl) => {
    const { default: api, authApi } = await import("./client");
    const original = api.defaults.adapter;
    const originalCookie = document.cookie;
    document.cookie = "browser_csrf_token=session";
    const started = Promise.withResolvers<void>();
    const completion = Promise.withResolvers<void>();
    const requests: string[] = [];
    api.defaults.adapter = async (config) => {
      const url = config.url!;
      requests.push(url);
      const isLogout = url === signOutUrl;
      if (isLogout) {
        started.resolve();
        await completion.promise;
      } else if (url.endsWith("/login")) {
        document.cookie = "browser_csrf_token=replacement";
      }
      return { data: {}, status: isLogout && signOut === "logout" ? 204 : 200, statusText: "OK", headers: {}, config };
    };
    try {
      const logout = authApi[signOut]();
      clearSession();
      const login = authApi.login({ tenant_id: "tenant", email: "viewer@example.com", password: "fixture" });
      await Promise.race([started.promise, login]);
      expect(requests).toEqual([signOutUrl]);
      completion.resolve();
      await Promise.all([logout, login]);
      expect(requests).toEqual([signOutUrl, "/api/v1/auth/login"]);
    } finally {
      completion.resolve();
      api.defaults.adapter = original;
      document.cookie = originalCookie;
    }
  });

  it.each(["", "browser_csrf_token=replacement"])(
    "retries an unconfirmed logout for the original sign-in after the cookie changes (%s)",
    async (replacementCookie) => {
      const { default: api, authApi, LogoutUnconfirmedError } = await import("./client");
      const original = api.defaults.adapter;
      const originalCookie = document.cookie;
      const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
      let confirmed = false;
      let signIns = 0;
      document.cookie = "browser_csrf_token=original; csrf_token=legacy";
      api.defaults.adapter = async (config) => {
        const response = { data: {}, status: 200, statusText: "OK", headers: {}, config };
        if (config.url === "/api/v1/auth/logout/session") {
          expect(JSON.parse(config.data)).toEqual({ proof: "original" });
          if (confirmed) return { ...response, status: 204 };
          throw new axios.AxiosError("Network error", "ERR_NETWORK", config);
        }
        if (config.url?.endsWith("/login")) signIns++;
        return response;
      };

      try {
        await authApi.me();
        if (!replacementCookie) document.cookie = "";
        const logout = authApi.logout();
        clearSession();
        await logout;
        document.cookie = replacementCookie;
        await expect(authApi.systemLogin({ email: "admin@example.com", password: "fixture" }))
          .rejects.toBeInstanceOf(LogoutUnconfirmedError);
        expect(signIns).toBe(0);

        confirmed = true;
        await authApi.login({ tenant_id: "tenant", email: "viewer@example.com", password: "fixture" });
        expect(signIns).toBe(1);
      } finally {
        api.defaults.adapter = async (config) => ({ data: {}, status: 204, statusText: "OK", headers: {}, config });
        await authApi.logout();
        api.defaults.adapter = original;
        document.cookie = originalCookie;
        warn.mockRestore();
      }
    },
  );

  it.each([
    ["accepted", false],
    ["refused for a draft changed elsewhere", true],
  ])("keeps the newly opened editor unchanged when a previous sign-in's write is %s", async (_, refused) => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    let finishWrite!: () => void;
    const writeResponse = new Promise<void>((resolve) => { finishWrite = resolve; });
    const writeStarted = Promise.withResolvers<void>();
    const sent: unknown[] = [];
    api.defaults.adapter = async (config) => {
      const response = { data: {}, status: 200, statusText: "OK", headers: {}, config };
      sent.push(config.headers.get("X-Model-Revision"));
      if (sent.length > 1) return response;
      writeStarted.resolve();
      await writeResponse;
      if (!refused) return { ...response, headers: { "x-model-revision": "5" } };
      const conflict = { ...response, status: 409, headers: { "x-model-revision-conflict": "5" } };
      throw new axios.AxiosError("409", "ERR_BAD_REQUEST", config, null, conflict);
    };
    const path = "/api/v1/projects/project/models/signed-in-again-model/measures/measure";
    const openModel = () =>
      useModelEditorStore.getState().setModel({
        modelId: "signed-in-again-model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null,
        draftRevision: 4,
      });
    openModel();
    try {
      const oldWrite = api.patch(path, {});
      const cancelled = expect(oldWrite).rejects.toMatchObject({ code: "ERR_CANCELED" });
      await writeStarted.promise;
      clearSession();
      openModel();
      finishWrite();
      await cancelled;
      expect(useModelEditorStore.getState()).toMatchObject({
        currentRevision: 0, isDirty: false, draftRevision: 4, revisionConflict: false,
      });

      await api.patch(path, {});
      expect(sent).toEqual(["4", "4"]);
      expect(useModelEditorStore.getState()).toMatchObject({ currentRevision: 1, isDirty: true });
    } finally {
      finishWrite();
      api.defaults.adapter = original;
      useModelEditorStore.getState().clearModel();
    }
  });
});

describe("editor draft revision on writes to the open model", () => {
  const path = "/api/v1/projects/project/models/revision-model";
  const openModel = () =>
    useModelEditorStore.getState().setModel({
      modelId: "revision-model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null, draftRevision: 4,
    });
  const ok = (config: InternalAxiosRequestConfig, headers: Record<string, string> = {}) =>
    ({ data: {}, status: 200, statusText: "OK", headers, config });

  afterEach(() => useModelEditorStore.getState().clearModel());

  it("counts only edits to the open model definition", async () => {
    const { default: api } = await import("./client");
    const adapter = async (config: InternalAxiosRequestConfig) => ok(config);
    openModel();
    for (const route of [
      "kpis/evaluate-batch", "kpis/k/evaluate", "kpis/evaluate-adhoc", "preferences/recently-used",
      "measures/validate-expression", "field-compatibility", "row-security/simulate", "named-sets/s/preview?limit=5",
      "impact/scan", "impact-analysis/query", "alerts/a/dismiss", "revalidate", "pivot-views",
      "saved-queries", "versions", "deploy", "undeploy", "export", "import", "pockets/dry-run",
    ]) await api.post(`${path}/${route}`, {}, { adapter });
    await api.put(`${path}/preferences/favourite`, {}, { adapter });
    await api.delete(`${path}/saved-queries/id`, { adapter });
    await api.patch(path, { canvas_layout: {} }, { adapter });
    expect(useModelEditorStore.getState()).toMatchObject({ isDirty: false, currentRevision: 0 });

    await api.patch(path, { display_name: "Sales" }, { adapter });
    for (const route of ["dimensions", "measures", "joins", "kpis", "sources/s/tables", "fact-group-assistant/apply"]) {
      await api.post(`${path}/${route}`, {}, { adapter });
    }
    await api.delete(`${path}/kpis/k`, { adapter });
    expect(useModelEditorStore.getState()).toMatchObject({ isDirty: true, currentRevision: 8 });
  });

  it("counts a KPI version restore once and its qualification not at all", async () => {
    const { default: api, kpisApi } = await import("./client");
    const original = api.defaults.adapter;
    let refuseRestore = true;
    api.defaults.adapter = async (config) => {
      const qualification = (config.params as URLSearchParams).get("validate_only") === "true";
      if (!qualification && refuseRestore) {
        const refused = { ...ok(config), status: 422 };
        throw new axios.AxiosError("422", "ERR_BAD_REQUEST", config, null, refused);
      }
      return ok(config);
    };
    const scope = { personaId: "p", factGroupId: null, deployedVersionId: "v", modelPersonas: {}, modelFactGroups: {} };
    openModel();
    try {
      await kpisApi.revert("project", "revision-model", "kpi", 3, { ...scope, validateOnly: true });
      await expect(kpisApi.revert("project", "revision-model", "kpi", 3, scope)).rejects.toThrow();
      expect(useModelEditorStore.getState()).toMatchObject({ isDirty: false, currentRevision: 0 });

      refuseRestore = false;
      await kpisApi.revert("project", "revision-model", "kpi", 3, { ...scope, validateOnly: true });
      await kpisApi.revert("project", "revision-model", "kpi", 3, scope);
      expect(useModelEditorStore.getState()).toMatchObject({ isDirty: true, currentRevision: 1 });
    } finally {
      api.defaults.adapter = original;
    }
  });

  it("sends one write at a time, each carrying the revision the previous write returned", async () => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    const sent: unknown[] = [];
    const firstStarted = Promise.withResolvers<void>();
    const releaseFirst = Promise.withResolvers<void>();
    let revision = 4;
    api.defaults.adapter = async (config) => {
      sent.push(config.headers.get("X-Model-Revision"));
      if (sent.length === 1) {
        firstStarted.resolve();
        await releaseFirst.promise;
      }
      revision += 1;
      return ok(config, { "x-model-revision": String(revision) });
    };
    openModel();
    try {
      const first = api.patch(path, { canvas_layout: {} });
      const second = api.post(`${path}/measures`, {});
      await firstStarted.promise;
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(sent).toEqual(["4"]);

      releaseFirst.resolve();
      await Promise.all([first, second]);
      expect(sent).toEqual(["4", "5"]);
      expect(useModelEditorStore.getState().draftRevision).toBe(6);
    } finally {
      releaseFirst.resolve();
      api.defaults.adapter = original;
    }
  });

  /** Bug-14676, Bug-18021. */
  it("carries the original revision after an acknowledgement-delayed layout write outlives its editor opening", async () => {
    const { default: api, modelsApi } = await import("./client");
    const { captureModelDraftWrite } = await import("./modelDraftRevision");
    const original = api.defaults.adapter;
    const modelId = "acknowledgement-delayed-layout";
    const openLayoutModel = () => useModelEditorStore.getState().setModel({
      modelId, lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null, draftRevision: 4,
    });
    const sent: unknown[] = [];
    const firstResponse = Promise.withResolvers<void>();
    api.defaults.adapter = async (config) => {
      sent.push(config.headers.get("X-Model-Revision"));
      if (sent.length === 1) await firstResponse.promise;
      return ok(config, { "x-model-revision": String(4 + sent.length) });
    };
    openLayoutModel();
    try {
      const first = modelsApi.update("project", modelId, { canvas_layout_changes: { notes: "Edited" } });
      const secondContext = captureModelDraftWrite(modelId);
      useModelEditorStore.getState().clearModel();
      openLayoutModel();
      firstResponse.resolve();
      await first;
      await modelsApi.update("project", modelId, { canvas_layout_changes: { notes: "Original" } }, secondContext);
      expect(sent).toEqual(["4", "5"]);
      expect(useModelEditorStore.getState().draftRevision).toBe(4);
    } finally {
      firstResponse.resolve();
      api.defaults.adapter = original;
    }
  });

  it("marks the editor stale when a write is refused for a draft changed elsewhere", async () => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    api.defaults.adapter = async (config) => {
      const refused = { ...ok(config, { "x-model-revision-conflict": "9" }), status: 409 };
      throw new axios.AxiosError("409", "ERR_BAD_REQUEST", config, null, refused);
    };
    openModel();
    const openedAt = useModelEditorStore.getState().draftRevision;
    try {
      await expect(api.patch(`${path}/measures/m1`, {})).rejects.toMatchObject({ response: { status: 409 } });
      expect(useModelEditorStore.getState()).toMatchObject({ revisionConflict: true, draftRevision: openedAt });
    } finally {
      api.defaults.adapter = original;
    }
  });

  it("keeps a queued write's own revision when another model opens before it is sent", async () => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    const sent: unknown[] = [];
    const firstStarted = Promise.withResolvers<void>();
    const releaseFirst = Promise.withResolvers<void>();
    openModel();
    const openedAt = useModelEditorStore.getState().draftRevision!;
    api.defaults.adapter = async (config) => {
      sent.push(config.headers.get("X-Model-Revision"));
      if (sent.length === 1) {
        firstStarted.resolve();
        await releaseFirst.promise;
        return ok(config, { "x-model-revision": String(openedAt + 1) });
      }
      const refused = { ...ok(config, { "x-model-revision-conflict": String(openedAt + 2) }), status: 409 };
      throw new axios.AxiosError("409", "ERR_BAD_REQUEST", config, null, refused);
    };
    try {
      const first = api.patch(path, { canvas_layout: { step: 1 } });
      const second = api.patch(path, { canvas_layout: { step: 2 } });
      const secondRefused = expect(second).rejects.toMatchObject({ response: { status: 409 } });
      await firstStarted.promise;
      useModelEditorStore.getState().setModel({
        modelId: "next-model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null, draftRevision: 30,
      });

      releaseFirst.resolve();
      await first;
      await secondRefused;
      expect(sent).toEqual([String(openedAt), String(openedAt + 1)]);
      expect(useModelEditorStore.getState()).toMatchObject({
        modelId: "next-model", draftRevision: 30, revisionConflict: false,
      });
    } finally {
      releaseFirst.resolve();
      api.defaults.adapter = original;
    }
  });

  it.each([
    ["accepted", false],
    ["refused", true],
  ])("keeps a reopened model at the revision it loaded when a write from its earlier opening is %s", async (_, refused) => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    const reopenedPath = "/api/v1/projects/project/models/reopened-model";
    const openReopened = () =>
      useModelEditorStore.getState().setModel({
        modelId: "reopened-model", lastSavedVersion: 1, deployedVersion: 1, lastDeployedAt: null, draftRevision: 4,
      });
    const sent: unknown[] = [];
    const firstStarted = Promise.withResolvers<void>();
    const releaseFirst = Promise.withResolvers<void>();
    const changedElsewhere = (config: InternalAxiosRequestConfig) => {
      const response = { ...ok(config, { "x-model-revision-conflict": "5" }), status: 409 };
      return new axios.AxiosError("409", "ERR_BAD_REQUEST", config, null, response);
    };
    api.defaults.adapter = async (config) => {
      sent.push(config.headers.get("X-Model-Revision"));
      if (sent.length > 1) throw changedElsewhere(config);
      firstStarted.resolve();
      await releaseFirst.promise;
      if (refused) throw changedElsewhere(config);
      return ok(config, { "x-model-revision": "5" });
    };
    openReopened();
    try {
      const first = api.patch(`${reopenedPath}/measures/m1`, {});
      const settled = refused
        ? expect(first).rejects.toMatchObject({ response: { status: 409 } })
        : first;
      await firstStarted.promise;
      useModelEditorStore.getState().clearModel();
      openReopened();

      releaseFirst.resolve();
      await settled;
      expect(useModelEditorStore.getState()).toMatchObject({
        currentRevision: 0, isDirty: false, draftRevision: 4, revisionConflict: false,
      });

      await expect(api.patch(`${reopenedPath}/measures/m2`, {})).rejects.toMatchObject({ response: { status: 409 } });
      expect(sent).toEqual(["4", "4"]);
      expect(useModelEditorStore.getState().revisionConflict).toBe(true);

      useModelEditorStore.getState().clearModel();
      openReopened();
      expect(useModelEditorStore.getState().draftRevision).toBe(4);
    } finally {
      releaseFirst.resolve();
      api.defaults.adapter = original;
    }
  });

  it("leaves reads and writes to other models without a revision", async () => {
    const { default: api } = await import("./client");
    const original = api.defaults.adapter;
    const sent: unknown[] = [];
    api.defaults.adapter = async (config) => {
      sent.push(config.headers.get("X-Model-Revision"));
      return ok(config);
    };
    openModel();
    try {
      await api.get(path);
      await api.patch("/api/v1/projects/project/models/other-model", {});
      expect(sent).toEqual([undefined, undefined]);
    } finally {
      api.defaults.adapter = original;
    }
  });
});

it("applies refreshed service addresses to existing clients and preserves explicit Edge requests", async () => {
  const api = (await import("./client")).default;
  const router = createSecondaryApi(queryRouterBaseUrl);
  const override = vi.spyOn(systemDefaults, "apiBaseOverrideFor");
  const adapter = async (config: InternalAxiosRequestConfig) => ({
    config, data: config.baseURL, headers: {}, status: 200, statusText: "OK",
  });
  try {
    override.mockImplementation(service => "/" + service);
    expect((await api.get("/probe", { adapter })).data).toBe("/model_service");
    expect((await router.get("/probe", { adapter })).data).toBe("/query_router");
    override.mockReturnValue("/updated");
    expect((await router.get("/probe", { adapter })).data).toBe("/updated");
    expect((await api.get("/probe", { adapter, baseURL: "" })).data).toBe("");
  } finally {
    override.mockRestore();
  }
});

it("sends the private link only in the discovery header and starts both providers without it", async () => {
  const request = vi.spyOn(axios.Axios.prototype, "request").mockResolvedValue({ data: {} });
  try {
    await ssoApi.getBackends("acme", "private-key");
    const config = request.mock.calls[0][0] as AxiosRequestConfig;
    expect(axios.getUri(config)).toBe("/api/v1/auth/backends?tenant_id=acme");
    expect(config.headers?.["X-Tessallite-Signin-Key"]).toBe("private-key");
    expect(ssoApi.samlLoginUrl("acme")).toBe("/api/v1/auth/saml/login?tenant_id=acme");
    expect(ssoApi.oidcLoginUrl("acme")).toBe("/api/v1/auth/oidc/login?tenant_id=acme");
  } finally {
    request.mockRestore();
  }
});

// Bug-14568: a refused download (YAML or LookML export, query-log or audit
// CSV) arrives with its JSON reason inside a Blob; the caller must be able to
// read the server's detail rather than fall back to a generic message.
it("exposes the server's reason when a blob download is refused", async () => {
  const { default: api } = await import("./client");
  const { lookmlExportApi } = await import("./importExportApi");
  const { extractApiError } = await import("../utils/extractApiError");
  const original = api.defaults.adapter;
  api.defaults.adapter = async (config) => {
    const body = new Blob([JSON.stringify({ detail: "Tenant admin access required" })], {
      type: "application/json",
    });
    const response = { data: body, status: 403, statusText: "", headers: {}, config };
    throw new axios.AxiosError("403", "ERR_BAD_REQUEST", config, null, response);
  };
  try {
    const err = await lookmlExportApi.exportModel("p1", "m1", "conn").catch((e: unknown) => e);
    expect(extractApiError(err, "fallback")).toBe("Tenant admin access required");
  } finally {
    api.defaults.adapter = original;
  }
});
