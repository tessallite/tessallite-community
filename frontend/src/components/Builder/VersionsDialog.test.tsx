import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import VersionsDialog from "./VersionsDialog";
import en from "../../i18n";
import { useModelEditorStore } from "../../store/useModelEditorStore";

// Bug-6201 / F-013-01: Revert must send the language-neutral version ID to the
// backend, not the localized typed-confirm phrase (versions.py only accepts the
// version UUID or the English "revert to v{N}" phrase). Sending the localized
// phrase 400s on every non-English locale, making rollback unusable there.

const revertMock = vi.fn().mockResolvedValue({ status: "ok" });
const deployMock = vi.fn();
const listMock = vi.fn();
const retryGitMock = vi.fn();

vi.mock("../../api/versionsApi", async () => {
  const actual = await vi.importActual<typeof import("../../api/versionsApi")>(
    "../../api/versionsApi",
  );
  return {
    ...actual,
    versionsApi: {
      ...actual.versionsApi,
      list: (...args: unknown[]) => listMock(...args),
      revert: (...args: unknown[]) => revertMock(...args),
      deploy: (...args: unknown[]) => deployMock(...args),
      retryGitSync: (...args: unknown[]) => retryGitMock(...args),
    },
    isSingletonDiff: () => false,
  };
});

// Bug-7616: Revert is gated on isTenantAdmin() (backend require_role("admin")),
// which reads user_role from localStorage. Default the tests to a tenant admin
// so the Revert button renders; the gating test overrides this.
function setRole(role: string) {
  localStorage.setItem("user_role", role);
}

// VersionDiffPanel is imported at module load but only rendered on the diff
// tab; stub it so the test doesn't pull its dependency tree.
vi.mock("./VersionDiffPanel", () => ({ default: () => null }));

// G-013-02: revert is offered to a PROJECT-scoped admin via the server-derived
// caller_can_admin on the model-detail response. Mock useModel so the test can
// set that flag without a real query.
let callerCanAdmin: boolean | null = null;
vi.mock("../../api/hooks", () => ({
  useModel: () => ({ data: { caller_can_admin: callerCanAdmin, caller_can_author: true } }),
}));

const confirmMock = vi.fn().mockResolvedValue(true);
vi.mock("../Confirm", () => ({
  useConfirm: () => confirmMock,
}));

let canAuthor = true;
vi.mock("../../auth/useCanAuthorModel", () => ({ useCanAuthorModel: () => canAuthor }));

const PROJECT_ID = "proj-1";
const MODEL_ID = "model-1";
const VERSION_ID = "11111111-2222-3333-4444-555555555555";

function renderDialog() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
  const result = render(
    <QueryClientProvider client={qc}>
      <VersionsDialog
        open
        onClose={() => {}}
        projectId={PROJECT_ID}
        modelId={MODEL_ID}
      />
    </QueryClientProvider>,
  );
  return { ...result, invalidateSpy, qc };
}

/** All query keys invalidated by the revert success handler this run. */
function invalidatedKeys(spy: ReturnType<typeof vi.spyOn>): unknown[][] {
  return spy.mock.calls
    .map((c) => (c[0] as { queryKey?: unknown[] } | undefined)?.queryKey)
    .filter((k): k is unknown[] => Array.isArray(k));
}

describe("VersionsDialog revert (Bug-6201)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    callerCanAdmin = null;
    canAuthor = true;
    // Revert is admin-gated (Bug-7616); default these tests to an admin.
    setRole("tenant_admin");
    confirmMock.mockResolvedValue(true);
    revertMock.mockResolvedValue({ status: "ok" });
    deployMock.mockReset();
    retryGitMock.mockReset();
    retryGitMock.mockResolvedValue({ git_save_status: "success" });
    listMock.mockResolvedValue([
      {
        id: VERSION_ID,
        version_number: 3,
        summary: "third",
        created_at: "2026-07-01T00:00:00Z",
        created_by: "someone@example.com",
        is_deployed: false,
      },
    ]);
  });

  it.each([
    ["remote_unavailable", "Remote unavailable"],
    ["credentials_rejected", "Credentials rejected"],
    ["concurrent_push", "Concurrent push"],
    ["remote_version_mismatch", "Remote version differs"],
    ["sync_failed", "Sync failed"],
    ["yaml_period_date_unsupported", "A calculated period date or key could not be exported"],
    ["yaml_source_binding_unsupported", "YAML could not preserve the model’s source connections"],
  ])("shows a safe Git failure and retries a saved version (%s)", async (code, label) => {
    listMock.mockResolvedValue([{ id: VERSION_ID, version_number: 3, summary: "third",
      created_at: "2026-07-01T00:00:00Z", created_by: "someone@example.com",
      is_deployed: false, git_save_status: "failure", git_save_error: code,
      git_save_attempts: 3, git_sync_attempt_limit: 5,
      git_deploy_status: "unknown", git_deploy_error: null }]);
    renderDialog();
    expect(await screen.findByText(new RegExp(label))).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry Git save" }));
    await waitFor(() => expect(retryGitMock).toHaveBeenCalledWith(PROJECT_ID, MODEL_ID, VERSION_ID, "save"));
  });

  it("shows the backend reason when a Git retry is refused (Bug-10531)", async () => {
    listMock.mockResolvedValue([{ id: VERSION_ID, version_number: 3, summary: "third",
      created_at: "2026-07-01T00:00:00Z", created_by: "someone@example.com",
      is_deployed: false, git_save_status: "failure", git_save_error: "remote_unavailable",
      git_sync_attempt_limit: 5,
      git_deploy_status: "unknown", git_deploy_error: null }]);
    retryGitMock.mockRejectedValue(Object.assign(new Error("Request failed with status code 409"), {
      response: { data: { detail: "Git retry limit reached for this version." } },
    }));
    renderDialog();
    await userEvent.click(await screen.findByRole("button", { name: "Retry Git save" }));
    expect(
      await screen.findByText("Git retry could not be started: Git retry limit reached for this version."),
    ).toBeInTheDocument();
  });

  it("shows the deployed pointer and retries only its Git tag", async () => {
    listMock.mockResolvedValue([{ id: VERSION_ID, version_number: 3, summary: "third",
      created_at: "2026-07-01T00:00:00Z", created_by: "someone@example.com",
      is_deployed: true, git_save_status: "success", git_save_error: null,
      git_deploy_attempts: 3, git_sync_attempt_limit: 5,
      git_deploy_status: "failure", git_deploy_error: "remote_unavailable" }]);
    renderDialog();
    expect(await screen.findByText("Currently serving")).toBeInTheDocument();
    expect(screen.getByText(/Deploy: Failed/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry Git deploy" }));
    await waitFor(() => expect(retryGitMock).toHaveBeenCalledWith(PROJECT_ID, MODEL_ID, VERSION_ID, "deploy"));
    expect(screen.getByText("Currently serving")).toBeInTheDocument();
  });

  it("shows when the configured limits for save and deploy have been reached", async () => {
    listMock.mockResolvedValue([{ id: VERSION_ID, version_number: 3, summary: "third",
      created_at: "2026-07-01T00:00:00Z", created_by: "someone@example.com",
      is_deployed: false, git_save_status: "not_configured", git_save_error: null,
      git_save_attempts: 2, git_sync_attempt_limit: 2 },
    { id: "deployed-version", version_number: 2, summary: "second",
      created_at: "2026-06-30T00:00:00Z", created_by: "someone@example.com",
      is_deployed: true, git_save_status: "success",
      git_deploy_attempts: 2, git_sync_attempt_limit: 2, git_deploy_status: "failure" }]);
    renderDialog();
    expect(await screen.findByText(/Save: Not configured/)).toBeInTheDocument();
    expect(screen.getAllByText("Retry limit reached")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Retry Git save" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry Git deploy" })).not.toBeInTheDocument();
  });

  it("sends the version ID to the API, not the localized confirm phrase", async () => {
    renderDialog();

    // Wait for the version row to render, then click its Revert button.
    const revertButton = await screen.findByText(/revert/i, {
      selector: "button",
    });
    await userEvent.click(revertButton);

    await waitFor(() => expect(revertMock).toHaveBeenCalledTimes(1));
    // versionsApi.revert(projectId, modelId, versionId, confirmText)
    expect(revertMock).toHaveBeenCalledWith(
      PROJECT_ID,
      MODEL_ID,
      VERSION_ID,
      VERSION_ID,
    );
  });

  it("does not revert when the confirmation is dismissed", async () => {
    confirmMock.mockResolvedValue(false);
    renderDialog();

    const revertButton = await screen.findByText(/revert/i, {
      selector: "button",
    });
    await userEvent.click(revertButton);

    // Give any pending microtasks a chance to run.
    await waitFor(() => expect(confirmMock).toHaveBeenCalledTimes(1));
    expect(revertMock).not.toHaveBeenCalled();
  });

  // Bug-7616: Revert is offered only to admins (backend require_role("admin")).
  it("hides the Revert button for a non-admin (modeler)", async () => {
    setRole("modeler");
    renderDialog();
    // The version row still renders (Deploy is present for modelers).
    await screen.findByText(/deploy/i, { selector: "button" });
    expect(
      screen.queryByRole("button", { name: /revert/i }),
    ).not.toBeInTheDocument();
  });

  // G-013-02: a PROJECT-scoped admin (not a tenant/system admin) may revert on
  // the backend; the button must be reachable for them via caller_can_admin.
  it("shows Revert for a project admin (caller_can_admin) who is not tenant admin", async () => {
    setRole("modeler"); // not a tenant/system admin
    callerCanAdmin = true; // but holds project admin for this model
    renderDialog();
    expect(
      await screen.findByRole("button", { name: /revert/i }),
    ).toBeInTheDocument();
  });

  // F-013-04: the governance-preserved note must be shown after a revert so an
  // admin knows security/certification were NOT rolled back.
  it("shows governance and restore warnings after a successful revert", async () => {
    revertMock.mockResolvedValue({
      status: "ok",
      governance_preserved: true,
      governance_preserved_note:
        "Governance preserved: personas, row security and data tags were not rolled back.",
      restore_warnings: ["Ignored retired attribute relationships."],
    });
    renderDialog();
    const revertButton = await screen.findByText(/revert/i, {
      selector: "button",
    });
    await userEvent.click(revertButton);
    await waitFor(() =>
      expect(screen.getByText(/governance preserved/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/ignored retired attribute relationships/i)).toBeInTheDocument();
  });

  // Bug-14741: the outcome says whether the restored version was deployed.
  it.each([true, false])("reports refresh policies only on publication (published=%s)", async (published) => {
    const key = published ? "versions.revertPublishedNote" : "versions.revertNotPublishedNote";
    revertMock.mockResolvedValue({ status: "ok", published, governance_preserved_note: "Governance kept." });
    renderDialog();
    await userEvent.click(await screen.findByText(/revert/i, { selector: "button" }));
    const result = await screen.findByText(/Governance kept/);
    expect(result).toHaveTextContent(en[key]);
    expect(result).toHaveTextContent(en["versions.restoreAggregatePolicy"]);
    expect(result.textContent?.includes(en["versions.restoreRefreshPolicy"])).toBe(published);
  });

  // Bug-14739: a caller who cannot author the model is not offered Deploy.
  it("offers Deploy only to a caller who may author the model", async () => {
    setRole("modeler");
    canAuthor = false;
    renderDialog();
    expect(await screen.findByText("v3")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /deploy/i })).not.toBeInTheDocument();
  });

  // Bug-14563: deploying a saved version moves only the deploy pointer; the
  // draft's unsaved edits stay marked unsaved.
  it("keeps unsaved edits marked unsaved after deploying a saved version", async () => {
    act(() => {
      useModelEditorStore.getState().clearModel();
      useModelEditorStore.getState().setModel({
        modelId: MODEL_ID, lastSavedVersion: 3, deployedVersion: null, lastDeployedAt: null,
      });
      useModelEditorStore.getState().markDirty();
    });
    deployMock.mockResolvedValue({
      status: "ok", deployed_version_id: VERSION_ID, last_deployed_at: "2026-07-02T00:00:00Z",
    });
    renderDialog();
    await userEvent.click(await screen.findByRole("button", { name: /deploy/i }));
    await waitFor(() => expect(useModelEditorStore.getState().deployedVersion).toBe(3));
    expect(useModelEditorStore.getState().lastDeployedAt).toBe("2026-07-02T00:00:00Z");
    expect(useModelEditorStore.getState().isDirty).toBe(true);
  });

  // Bug-7616: a Revert failure must surface an error, not vanish silently.
  it("surfaces an error when Revert fails", async () => {
    revertMock.mockRejectedValue({
      response: { data: { detail: "boom" } },
    });
    renderDialog();
    const revertButton = await screen.findByText(/revert/i, {
      selector: "button",
    });
    await userEvent.click(revertButton);
    await waitFor(() =>
      expect(screen.getByText(/revert failed/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/boom/i)).toBeInTheDocument();
  });

  it("renders every structured offender and leaves the deployed state unchanged", async () => {
    deployMock.mockRejectedValue({
      response: {
        data: {
          detail: {
            code: "JOIN_POPULATION_BLOCKED",
            message: "deployment refused",
            threshold: 0.15,
            joins: [
              {
                join_id: "join-1",
                join_label: "Fact.customer_id ↔ Customer.id",
                population_participation: "undeclared",
                status: "BLOCKED",
                row_effect_ratio: 0.2,
                reason: "measured row effect exceeds threshold",
              },
              {
                join_id: "join-2",
                join_label: "Fact.region_id ↔ Region.id",
                population_participation: "enrichment_only",
                status: "BLOCKED",
                row_effect_ratio: 0.18,
                reason: "filtering enrichment effect exceeds threshold",
              },
            ],
          },
        },
      },
    });
    listMock.mockResolvedValue([
      {
        id: VERSION_ID,
        version_number: 3,
        summary: "third",
        created_at: "2026-07-01T00:00:00Z",
        created_by: "someone@example.com",
        is_deployed: false,
      },
    ]);
    renderDialog();

    const deployButton = await screen.findByRole("button", { name: /deploy/i });
    await userEvent.click(deployButton);
    await waitFor(() => expect(deployMock).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByTestId("join-population-blocked-notice")).toBeInTheDocument(),
    );
    expect(screen.getByText("Fact.customer_id ↔ Customer.id")).toBeInTheDocument();
    expect(screen.getByText("Fact.region_id ↔ Region.id")).toBeInTheDocument();
    expect(screen.queryByText(/deployment refused/)).not.toBeInTheDocument();
  });

  it.each([
    { action: "Deploy", mutate: deployMock },
    { action: "Revert", mutate: revertMock },
  ])("shows fact-group blocking items when $action is refused", async ({ action, mutate }) => {
    mutate.mockRejectedValue({
      response: {
        data: {
          detail: {
            code: "FACT_GROUP_ASSISTANT_BLOCKED",
            message: "Deployment refused: a fact group has facts that are not linked.",
            items: [
              { key: "k1", kind: "group_not_connected", group_id: "g1", table_ids: ["t1", "t2"], situation: null },
            ],
          },
        },
      },
    });
    listMock.mockResolvedValue([
      {
        id: VERSION_ID,
        version_number: 3,
        summary: "third",
        created_at: "2026-07-01T00:00:00Z",
        created_by: "someone@example.com",
        is_deployed: false,
      },
    ]);
    renderDialog();

    await userEvent.click(await screen.findByRole("button", { name: action }));
    await waitFor(() =>
      expect(screen.getByTestId("join-population-blocked-notice")).toBeInTheDocument(),
    );
    expect(
      screen.getByText("Deployment refused: a fact group has facts that are not linked."),
    ).toBeInTheDocument();
    expect(screen.getByText(/Facts in this group are not linked/)).toBeInTheDocument();
  });

  // Bug-7152: revert must also invalidate the schema-v3 caches that live under
  // independent React Query keys (alias map, model settings, translations),
  // otherwise those panels show stale pre-revert data.
  it("invalidates alias-map, model-settings and translations caches on revert", async () => {
    const { invalidateSpy, qc } = renderDialog();
    qc.setQueryData(["models", PROJECT_ID], [{ id: MODEL_ID, last_saved_version_number: 2 }]);
    const revertButton = await screen.findByText(/revert/i, { selector: "button" });
    await userEvent.click(revertButton);
    await waitFor(() => expect(revertMock).toHaveBeenCalledTimes(1));

    await waitFor(() => {
      const keys = invalidatedKeys(invalidateSpy);
      const hasPrefix = (prefix: string) =>
        keys.some(
          (k) => k[0] === prefix && k[1] === PROJECT_ID && k[2] === MODEL_ID,
        );
      expect(qc.getQueryState(["models", PROJECT_ID])?.isInvalidated).toBe(true);
      expect(hasPrefix("alias-map")).toBe(true);
      expect(hasPrefix("model-settings")).toBe(true);
      expect(hasPrefix("translations")).toBe(true);
    });
  });
});

// Deployment status must not change the numeric history order.
describe("VersionsDialog history table — newest version first", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    setRole("tenant_admin");
    confirmMock.mockResolvedValue(true);
  });

  function versionOrderInTable(): number[] {
    return screen
      .getAllByText(/^v\d+$/)
      .map((el) => Number(el.textContent!.slice(1)));
  }

  it("keeps an older deployed version in numeric order below newer drafts", async () => {
    // Even an unordered response must render in descending numeric order.
    listMock.mockResolvedValue([
      { id: "v1", version_number: 1, summary: "first", created_at: "2026-07-01T00:00:00Z", created_by: "a@x.com", is_deployed: false },
      { id: "v2", version_number: 2, summary: "second", created_at: "2026-07-02T00:00:00Z", created_by: "a@x.com", is_deployed: true },
      { id: "v3", version_number: 3, summary: "third", created_at: "2026-07-03T00:00:00Z", created_by: "a@x.com", is_deployed: false },
    ]);
    renderDialog();

    await waitFor(() => expect(versionOrderInTable()).toEqual([3, 2, 1]));
    // The deployed row still carries its "currently serving" marker.
    expect(screen.getByText("Currently serving")).toBeInTheDocument();
  });

  it("keeps version actions pinned inside a horizontally constrained dialog", async () => {
    listMock.mockResolvedValue([
      { id: "v23", version_number: 23, summary: "a long saved-version summary", created_at: "2026-09-12T13:57:41Z", created_by: "admin@example.com", is_deployed: false },
      { id: "v22", version_number: 22, summary: "currently serving", created_at: "2026-09-12T03:16:10Z", created_by: "seed", is_deployed: true },
    ]);
    renderDialog();

    const deployButton = await screen.findByRole("button", { name: /deploy/i });
    const actionCell = deployButton.closest("td");
    expect(actionCell).toHaveAttribute("data-testid", "version-actions-cell");
    expect(actionCell).toHaveStyle({ position: "sticky", right: "0px" });
    expect(screen.getByTestId("version-actions-header")).toHaveStyle({
      position: "sticky",
      right: "0px",
    });
  });

  it("sorts versions numerically when nothing is deployed", async () => {
    listMock.mockResolvedValue([
      { id: "v2", version_number: 2, summary: "second", created_at: "2026-07-02T00:00:00Z", created_by: "a@x.com", is_deployed: false },
      { id: "v1", version_number: 1, summary: "first", created_at: "2026-07-01T00:00:00Z", created_by: "a@x.com", is_deployed: false },
    ]);
    renderDialog();

    await waitFor(() => expect(versionOrderInTable()).toEqual([2, 1]));
  });
});
