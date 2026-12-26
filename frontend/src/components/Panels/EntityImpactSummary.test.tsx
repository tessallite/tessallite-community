import { I18nContext, loadLocale } from "../../i18n";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { kpisApi, namedSetsApi } from "../../api/client";
import EntityImpactSummary from "./EntityImpactSummary";

vi.mock("../../api/client", () => ({
  kpisApi: { listUsage: vi.fn() },
  namedSetsApi: { listUsage: vi.fn() },
}));

function renderSummary(messages: Record<string, string>, entityType: "kpi" | "named_set") {
  render(
    <I18nContext.Provider value={messages}>
      <EntityImpactSummary
        entityType={entityType}
        entityId="revenue"
        entityName="Revenue"
        projectId="project"
        modelId="model"
      />
    </I18nContext.Provider>,
  );
}

describe("EntityImpactSummary", () => {
  it.each([
    ["en", "kpi", 1, 2, "The KPI Revenue is referenced in 1 workbook by 2 users."],
    ["en", "named_set", 1, 2, "The named set Revenue is referenced in 1 workbook by 2 users."],
    ["fr", "kpi", 1, 1, "Le KPI Revenue est utilisé dans 1 classeur par 1 utilisateur."],
    ["fr", "named_set", 2, 2, "Le jeu nommé Revenue est utilisé dans 2 classeurs par 2 utilisateurs."],
  ] as const)("reports distinct workbook and user counts in %s for a %s", async (locale, entityType, books, users, message) => {
    const usageApi = entityType === "kpi" ? kpisApi : namedSetsApi;
    vi.mocked(usageApi.listUsage).mockResolvedValue([
      { id: "a", workbook_id: "sales", reported_by: "alice" },
      { id: "b", workbook_id: books === 1 ? "sales" : "orders", reported_by: users === 1 ? "alice" : "bob" },
      { id: "c", workbook_id: books === 1 ? "sales" : "orders", reported_by: users === 1 ? "alice" : "bob" },
    ].map((entry) => ({
      worksheet: null,
      cell_reference: null,
      usage_type: "excel_insert",
      reported_at: "2026-01-01T00:00:00Z",
      ...entry,
    })));

    renderSummary(await loadLocale(locale), entityType);

    expect(await screen.findByText(new RegExp(message))).toBeVisible();
  });

  it.each([
    ["en", null, "alice", "Usage has been reported for Revenue"],
    ["fr", "sales", null, "Une utilisation de Revenue a été signalée"],
  ] as const)("reports incomplete usage in %s without inventing counts", async (locale, workbook, user, warning) => {
    vi.mocked(kpisApi.listUsage).mockResolvedValue([{
      id: "a",
      workbook_id: workbook,
      worksheet: null,
      cell_reference: null,
      usage_type: "excel_insert",
      reported_by: user,
      reported_at: "2026-01-01T00:00:00Z",
    }]);

    renderSummary(await loadLocale(locale), "kpi");

    const message = await screen.findByText(new RegExp(warning));
    expect(message).toBeVisible();
    expect(message).not.toHaveTextContent(/\d/);
  });

  it("shows that usage is unavailable when the lookup fails", async () => {
    vi.mocked(kpisApi.listUsage).mockRejectedValue(new Error("unavailable"));
    renderSummary(await loadLocale("en"), "kpi");
    expect(await screen.findByRole("alert")).toHaveTextContent("Usage could not be checked.");
  });
});
