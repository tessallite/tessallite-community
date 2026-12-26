import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import NamedSetsScorecardTab from "./NamedSetsScorecardTab";
import type { NamedSet } from "../../api/types";

const useNamedSetsMock = vi.fn();
const workingState = {
  personaId: null as string | null,
  setPersonaId: vi.fn(),
  factGroupId: null as string | null,
  setFactGroupId: vi.fn(),
  ready: true,
  loading: false,
  scope: {
    principalKey: "principal-1" as string | null,
    personaId: null as string | null,
    factGroupId: null as string | null,
    deployedVersionId: "v1" as string | null,
  },
};

vi.mock("../../api/hooks", () => ({
  useNamedSets: (...args: unknown[]) => useNamedSetsMock(...args),
  useBuilderWorkingScope: () => workingState,
}));

vi.mock("../Persona/PersonaPicker", () => ({
  default: ({ onChange }: { onChange: (id: string | null) => void }) => (
    <div>
      <button type="button" onClick={() => onChange("persona-1")}>Choose persona</button>
      <button type="button" onClick={() => onChange("persona-2")}>Choose second persona</button>
    </div>
  ),
}));

vi.mock("../../i18n", () => ({
  useT: () => (key: string) => key,
}));

vi.mock("../HelpIconButton", () => ({
  default: () => null,
}));

function makeSet(id: string, name: string, overrides: Partial<NamedSet> = {}): NamedSet {
  return {
    id,
    model_id: "model-1",
    name,
    display_name: name,
    description: `Description of ${name}`,
    display_folder: null,
    scope: 1,
    expression: "",
    dimensions: null,
    builder_definition: null,
    list_type: "advanced_mdx",
    certification_status: "draft",
    replacement_id: null,
    owner_user_id: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  } as NamedSet;
}

function renderTab() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <NamedSetsScorecardTab projectId="proj-1" modelId="model-1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  useNamedSetsMock.mockReset();
  workingState.personaId = null;
  workingState.factGroupId = null;
  workingState.ready = true;
  workingState.loading = false;
  workingState.scope = {
    principalKey: "principal-1",
    personaId: null,
    factGroupId: null,
    deployedVersionId: "v1",
  };
  workingState.setPersonaId.mockReset();
  workingState.setFactGroupId.mockReset();
});

describe("NamedSetsScorecardTab", () => {
  it("shows loading spinner while named sets load", () => {
    useNamedSetsMock.mockReturnValue({ data: undefined, isLoading: true });
    const { container } = renderTab();
    expect(container.querySelector("[role='progressbar']")).toBeTruthy();
  });

  it("shows empty state when no deployed named sets exist", () => {
    useNamedSetsMock.mockReturnValue({ data: [], isLoading: false });
    renderTab();
    expect(screen.getByText("namedSetsScorecard.noSetsTitle")).toBeTruthy();
  });

  // R3 (round-3 external review): a failed request must not collapse into
  // the "no deployed named sets" empty state — that misrepresents an outage
  // as a legitimate finding. Mirrors UsageAnalyticsTab's Bug-7459 guard.
  it("shows a retryable error, not the empty state, when the request fails", () => {
    const refetch = vi.fn();
    useNamedSetsMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch,
    });
    renderTab();
    expect(screen.getByText("namedSetsScorecard.loadError")).toBeTruthy();
    expect(screen.queryByText("namedSetsScorecard.noSetsTitle")).toBeNull();

    screen.getByText("common.retry").click();
    expect(refetch).toHaveBeenCalled();
  });

  it("renders deployed named sets by name", () => {
    useNamedSetsMock.mockReturnValue({
      data: [makeSet("s1", "Top Customers"), makeSet("s2", "Active Regions")],
      isLoading: false,
    });
    renderTab();
    expect(screen.getByText("Top Customers")).toBeTruthy();
    expect(screen.getByText("Active Regions")).toBeTruthy();
  });

  it("groups named sets by display_folder", () => {
    useNamedSetsMock.mockReturnValue({
      data: [
        makeSet("s1", "Top Customers", { display_folder: "Sales" }),
        makeSet("s2", "Active Regions", { display_folder: "Ops" }),
      ],
      isLoading: false,
    });
    renderTab();
    expect(screen.getAllByText(/Sales/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Ops/).length).toBeGreaterThan(0);
  });

  // Bug-9091 (R2-B02): this is the first real consumer of deployedOnly for
  // named sets — the guard is that it is a VIEWER (deployed_only=true), never
  // the live authoring list. Regressing the boolean here would silently
  // reopen the exact gap the external review caught: a certified-but-
  // undeployed edit leaking into what is supposed to be the deployed view.
  it("requests the DEPLOYED named-set list under the active working scope", () => {
    useNamedSetsMock.mockReturnValue({ data: [], isLoading: false });
    renderTab();
    expect(useNamedSetsMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      true,
      expect.objectContaining({ principalKey: "principal-1", deployedVersionId: "v1" }),
    );
  });

  it("shows a persona picker and withholds the unscoped named-set request when persona selection is required", () => {
    workingState.ready = false;
    workingState.loading = false;
    useNamedSetsMock.mockReturnValue({ data: undefined, isLoading: false });
    renderTab();
    expect(screen.getByRole("button", { name: "Choose persona" })).toBeInTheDocument();
    expect(screen.getByText("persona.scopeNotReady")).toBeInTheDocument();
    expect(useNamedSetsMock).toHaveBeenCalledWith(
      "proj-1",
      "model-1",
      true,
      expect.objectContaining({ principalKey: null }),
    );
    screen.getByRole("button", { name: "Choose persona" }).click();
    expect(workingState.setPersonaId).toHaveBeenCalledWith("persona-1");
  });

  it.each([
    ["persona selection is required", false],
    ["Automatic is permitted", true],
  ])("keeps the persona picker after a choice and requests each chosen persona's sets when %s", (_case, automatic) => {
    workingState.ready = automatic;
    useNamedSetsMock.mockImplementation((_p, _m, _deployed, scope: { personaId: string | null }) => ({
      data: scope.personaId ? [makeSet(`s-${scope.personaId}`, `Set for ${scope.personaId}`)] : [],
      isLoading: false,
    }));
    const view = renderTab();
    const choose = (name: string, personaId: string) => {
      screen.getByRole("button", { name }).click();
      expect(workingState.setPersonaId).toHaveBeenLastCalledWith(personaId);
      workingState.ready = true;
      workingState.personaId = personaId;
      workingState.scope = { ...workingState.scope, personaId };
      view.rerender(
        <QueryClientProvider client={new QueryClient()}>
          <NamedSetsScorecardTab projectId="proj-1" modelId="model-1" />
        </QueryClientProvider>,
      );
    };

    choose("Choose persona", "persona-1");
    expect(screen.getByText("Set for persona-1")).toBeInTheDocument();
    choose("Choose second persona", "persona-2");
    expect(useNamedSetsMock).toHaveBeenLastCalledWith(
      "proj-1",
      "model-1",
      true,
      expect.objectContaining({ personaId: "persona-2", principalKey: "principal-1" }),
    );
    expect(screen.getByText("Set for persona-2")).toBeInTheDocument();
    expect(screen.queryByText("Set for persona-1")).toBeNull();
  });

  it("renders title from i18n", () => {
    useNamedSetsMock.mockReturnValue({
      data: [makeSet("s1", "Top Customers")],
      isLoading: false,
    });
    renderTab();
    expect(screen.getByText("namedSetsScorecard.title")).toBeTruthy();
  });
});
