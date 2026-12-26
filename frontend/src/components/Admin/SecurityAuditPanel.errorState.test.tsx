/**
 * Bug-8145 — a failed security-audit request must render a distinct error
 * state with retry, not fall through to the empty "no queries with row
 * security" message. Before this fix, `SecurityAuditPanel` only branched on
 * `isLoading` and `items.length === 0`; an API failure produced `data ===
 * undefined`, `items` defaulted to `[]`, and the panel silently told an
 * administrator "no row-security queries" during an outage or auth failure —
 * the exact class of defect fixed for AuditLog.tsx under the same finding
 * (F-022-09).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const listMock = vi.fn();
const auditListMock = vi.fn();

vi.mock("../../api/client", () => ({
  securityAuditApi: {
    list: (...a: unknown[]) => listMock(...a),
  },
  auditApi: {
    list: (...a: unknown[]) => auditListMock(...a),
  },
}));

import SecurityAuditPanel from "./SecurityAuditPanel";

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SecurityAuditPanel />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  listMock.mockReset().mockResolvedValue({ items: [], total: 0 });
  auditListMock.mockReset();
});

describe("SecurityAuditPanel — API failure state (Bug-8145)", () => {
  it("renders a translated error state with retry, not the empty state, on API failure", async () => {
    listMock.mockRejectedValue(new Error("boom"));
    renderPanel();

    await waitFor(() =>
      expect(screen.getByText("Security audit events could not be loaded.")).toBeInTheDocument(),
    );
    expect(
      screen.queryByText("No queries with row-security rules applied."),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("retries the query when the retry action is clicked", async () => {
    listMock.mockRejectedValueOnce(new Error("boom"));
    listMock.mockResolvedValueOnce({ items: [], total: 0 });
    renderPanel();

    await waitFor(() =>
      expect(screen.getByText("Security audit events could not be loaded.")).toBeInTheDocument(),
    );

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() =>
      expect(screen.getByText("No queries with row-security rules applied.")).toBeInTheDocument(),
    );
    expect(listMock).toHaveBeenCalledTimes(2);
  });

  it("still shows the empty state (not an error) for a genuine zero-item response", async () => {
    listMock.mockResolvedValue({ items: [], total: 0 });
    renderPanel();

    await waitFor(() =>
      expect(
        screen.getByText("No queries with row-security rules applied."),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText("Security audit events could not be loaded.")).not.toBeInTheDocument();
  });
});

async function selectActivity(name: string) {
  await userEvent.click(screen.getByRole("combobox", { name: "Security activity" }));
  await userEvent.click(screen.getByRole("option", { name }));
}

it("shows the actor and target of a policy change from the tenant audit log", async () => {
  auditListMock.mockImplementation(async ({ target_type }) => target_type === "row_security_rule" ? {
    total: 1,
    items: [{
      id: "change",
      timestamp: "2026-11-15T10:00:00Z",
      actor_email: "owner@example.test",
      action: "security.rule_update",
      target_name: "North sales",
      detail: { changed_fields: ["is_enabled"] },
    }],
  } : { total: 0, items: [] });
  renderPanel();
  await selectActivity("Row policy changes");

  expect(await screen.findByText("owner@example.test")).toBeVisible();
  expect(screen.getByText("North sales")).toBeVisible();
  expect(screen.getByText("Fields changed: is_enabled")).toBeVisible();
  expect(screen.queryByLabelText("Filter by model ID")).toBeNull();
});

it("distinguishes a bypassed query from a flag that skipped no rules", async () => {
  auditListMock.mockImplementation(async ({ action }) => action === "query.rls_bypass" ? {
    total: 2,
    items: [
      {
        id: "bypass",
        action,
        timestamp: "2026-11-15T10:00:00Z",
        actor_email: "auditor@example.test",
        target_name: "Sales",
        detail: { persona_name: "Audit team", rule_count: 2, query_fingerprint: "5f0a18" },
      },
      {
        id: "inert",
        action,
        timestamp: "2026-11-15T09:00:00Z",
        target_name: "Purchases",
        detail: { persona_name: "Audit team", rule_count: 0, inert: true },
      },
    ],
  } : { total: 0, items: [] });
  renderPanel();
  await selectActivity("Row-security bypass records");

  expect(await screen.findByText("auditor@example.test")).toBeVisible();
  expect(screen.getByText("Row-security bypass recorded")).toBeVisible();
  expect(screen.getByText("Rules skipped: 2")).toBeVisible();
  expect(screen.getByText("Query fingerprint: 5f0a18")).toBeVisible();
  expect(screen.getByText("Bypass flag set. No active rules were skipped.")).toBeVisible();
  expect(screen.queryByText("Rules skipped: 0")).toBeNull();
});
