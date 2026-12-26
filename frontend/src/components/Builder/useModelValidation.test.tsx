/**
 * F-026-03: a failed model-alerts request must NOT be presented as an empty
 * (clean) server-issue list. The hook surfaces a persistent, retryable
 * "validation unavailable" issue when the alerts query errors, distinct from
 * the "no alerts" case.
 */
import { describe, it, expect, beforeEach, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { I18nContext } from "../../i18n";
import en from "../../i18n";
import { useBuilderStore } from "../../store/builderStore";

const listMock = vi.fn();
vi.mock("../../api/client", () => ({
  alertsApi: {
    list: (...args: unknown[]) => listMock(...args),
  },
}));

import { useModelValidation } from "./useModelValidation";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return createElement(
    QueryClientProvider,
    { client: qc },
    createElement(I18nContext.Provider, { value: en }, children),
  );
}

function issues() {
  return useBuilderStore.getState().validationIssues;
}

describe("useModelValidation feed status (F-026-03)", () => {
  beforeEach(() => {
    listMock.mockReset();
    useBuilderStore.getState().reset();
  });

  it("no server alerts -> no feed-unavailable issue (clean is genuinely clean)", async () => {
    listMock.mockResolvedValue([]);
    renderHook(
      () =>
        useModelValidation("p1", "m1", {
          tables: [{ id: "t1", table_type: "fact" } as never],
          joins: [],
          hasTarget: true,
          ready: true,
        }),
      { wrapper },
    );
    await waitFor(() => expect(listMock).toHaveBeenCalled());
    await waitFor(() =>
      expect(issues().some((i) => i.id === "validation-feed-unavailable")).toBe(false),
    );
  });

  it("alerts request fails -> a persistent 'validation unavailable' issue is surfaced", async () => {
    listMock.mockRejectedValue(new Error("network"));
    renderHook(
      () =>
        useModelValidation("p1", "m1", {
          tables: [{ id: "t1", table_type: "fact" } as never],
          joins: [],
          hasTarget: true,
          ready: true,
        }),
      { wrapper },
    );
    await waitFor(() =>
      expect(issues().some((i) => i.id === "validation-feed-unavailable")).toBe(true),
    );
    const feed = issues().find((i) => i.id === "validation-feed-unavailable")!;
    expect(feed.severity).toBe("warning");
    expect(feed.message).toBe(en["validation.feed.unavailable"]);
  });
});

describe("useModelValidation fact-group result", () => {
  beforeEach(() => {
    listMock.mockReset();
    useBuilderStore.getState().reset();
  });

  // Fact-group ownership and connectivity are the server's rule; the tray
  // shows its result and reads it again when the groups change (Bug-14179, Bug-18024).
  it("shows an active fact-group fault independently of the general feed", async () => {
    const faultDetail = "canonical fact sales must have exactly one FactGroup owner; found 0.";
    const fault = {
      id: "a1", model_id: "m1", severity: "error", category: "invalid_fact_group",
      title: "Fact group membership is invalid", detail: faultDetail,
      related_object_type: "model", related_object_id: "m1", first_seen_at: "", last_seen_at: "",
      occurrence_count: 1, resolved_at: null, dismissed_at: null, dismissed_by: null,
    };
    const operationalAlerts = Array.from({ length: 500 }, (_, index) => ({
      ...fault, id: `operational-${index}`, category: "refresh_failure",
      detail: "A source refresh failed.",
    }));
    let general: typeof fault[] = operationalAlerts;
    let structural = [fault];
    let structuralUnavailable = false;
    listMock.mockImplementation(async (_project, _model, options) => {
      if (options.category !== "invalid_fact_group") return general;
      if (structuralUnavailable) throw new Error("network");
      return structural;
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const stableWrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: qc }, createElement(I18nContext.Provider, { value: en }, children));
    const props = (bindings: string[]) => ({
      tables: [{ id: "sales", table_type: "fact" } as never],
      joins: [],
      hasTarget: true,
      factGroups: [{ id: "g1", table_bindings: bindings.map((model_table_id) => ({ model_table_id })) } as never],
      ready: true,
    });
    const faultIssues = () => issues().filter((issue) => issue.message.includes(faultDetail));
    const { rerender } = renderHook((p) => useModelValidation("p1", "m1", p), {
      wrapper: stableWrapper, initialProps: props([]),
    });
    await waitFor(() => expect(faultIssues()).toHaveLength(1));

    // The same structure in new arrays is not a change.
    rerender(props([]));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(listMock).toHaveBeenCalledTimes(2);

    // A fault present in both responses appears once.
    general = [fault, ...operationalAlerts.slice(1)];
    await act(async () => { await qc.invalidateQueries({ queryKey: ["alerts", "p1", "m1"] }); });
    expect(faultIssues()).toHaveLength(1);

    // The table rejoins its group. Even a general response that raced the
    // resolution cannot revive an alert the structural response has cleared.
    structural = [];
    rerender(props(["sales"]));
    await waitFor(() => expect(faultIssues()).toHaveLength(0));

    structuralUnavailable = true;
    await act(async () => { await qc.invalidateQueries({ queryKey: ["alerts", "p1", "m1"] }); });
    await waitFor(() => expect(issues().some((i) => i.id === "validation-feed-unavailable")).toBe(true));
  });
});
