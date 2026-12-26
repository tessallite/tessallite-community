import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { I18nContext } from "../i18n";
import en from "../i18n";

const tables = vi.hoisted(() => ({ data: [], isLoading: false, isSuccess: true }));
const modelResult = vi.hoisted(() => ({ data: null as any, error: null as unknown, isLoading: false, isError: false }));
const getDraftChanges = vi.hoisted(() => vi.fn());
const projectResult = vi.hoisted(() => ({
  data: { id: "project-1", display_name: "Project", slug: "project", caller_can_author: true },
  isError: false,
  error: null as unknown,
  isPending: false,
  isSuccess: true,
  refetch: vi.fn(),
}));
const hookModelArgs = vi.hoisted(() => ({
  dimensions: [] as string[],
  measures: [] as string[],
  hierarchies: [] as string[],
  sources: [] as string[],
}));

vi.mock("../api/hooks", () => {
  const query = { data: [], isLoading: false, isSuccess: true };
  return {
    useAggregates: () => query,
    useConnections: () => query,
    usePersonas: () => query,
    useAllModelTables: () => tables,
    useDimensions: (_p: string, m: string) => { hookModelArgs.dimensions.push(m); return query; },
    useFactGroups: () => query,
    useHierarchies: (_p: string, m: string) => { hookModelArgs.hierarchies.push(m); return query; },
    useJoins: () => query,
    useMeasures: (_p: string, m: string) => { hookModelArgs.measures.push(m); return query; },
    useModel: () => modelResult,
    useModelPolicyAccess: () => modelResult.data?.caller_can_author === true,
    usePockets: () => query,
    useProject: () => projectResult,
    useSources: (_p: string, m: string) => { hookModelArgs.sources.push(m); return query; },
    useTargets: () => query,
  };
});

vi.mock("../api/client", () => ({
  default: { get: getDraftChanges },
  modelsApi: { update: vi.fn().mockResolvedValue({}) },
}));

vi.mock("../components/Confirm", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

vi.mock("../components/Builder/Canvas", () => ({
  default: () => <div data-testid="canvas" />,
}));
vi.mock("../components/Panels/ModelDetails/PublishedModelFields", () => ({
  default: () => <div>Published model fields</div>,
}));
vi.mock("../components/Builder/Drawer", () => ({
  default: ({ children }: { children: ReactNode }) => {
    const panel = useBuilderStore((state) => state.activePanel);
    return ((!modelResult.data?.caller_can_author && (panel === "aggregates" || panel === "pockets")) ||
      panel === "conformed-dimensions" || panel === "connections" || panel === "row-security")
      ? <div>{children}</div>
      : null;
  },
}));
vi.mock("../components/Builder/MiniTabs", () => ({
  default: () => <div data-testid="mini-tabs" />,
}));
vi.mock("../components/Builder/StatusBar", () => ({
  default: () => <div data-testid="status-bar" />,
}));
vi.mock("../components/Builder/Toolbelt", () => ({
  default: () => <div data-testid="toolbelt" />,
}));
vi.mock("../components/Panels/ConformedDimensionsPanel", () => ({
  default: () => <div data-testid="conformed-dimensions-content" />,
}));
vi.mock("../components/Panels/ConnectionsPanel", () => ({
  default: () => <div>Project connection details</div>,
}));
vi.mock("../components/Panels/RowSecurityPanel", () => ({
  default: () => <div>Row-security policy details</div>,
}));
vi.mock("../components/Settings/ModelConfigDrawer", () => ({
  default: ({ open }: { open: boolean }) => open ? <div data-testid="settings-content" /> : null,
}));
vi.mock("../components/Builder/ValidationTray", () => ({
  default: () => <div data-testid="validation-tray" />,
}));
vi.mock("../components/Builder/UnsavedChangesGuard", () => ({
  default: () => null,
}));
vi.mock("../components/Builder/ShortcutHelpDialog", () => ({
  default: () => null,
}));
vi.mock("../components/Builder/useModelValidation", () => ({
  useModelValidation: vi.fn(),
}));
vi.mock("../hooks/useGlobalShortcuts", () => ({
  useGlobalShortcuts: vi.fn(),
}));
vi.mock("../components/HelpIconButton", () => ({
  default: () => null,
}));

// The header's data-bound children have their own tests; here they are inert.
vi.mock("../components/Builder/header/ViewAsPicker", () => ({
  default: () => <div data-testid="persona-picker" />,
}));
vi.mock("../components/Builder/header/PersonaViewBanner", () => ({
  default: () => null,
}));
vi.mock("../components/Builder/header/ModelSearchDialog", () => ({
  default: () => null,
}));
vi.mock("../components/EditionBadge", () => ({ default: () => null }));
vi.mock("../components/LocaleSelector", () => ({ default: () => null }));
vi.mock("../components/AccountMenuButton", () => ({ default: () => null }));
vi.mock("../hooks/useTenantBranding", () => ({ useTenantBranding: () => ({ data: undefined }) }));

import ModelBuilder from "./ModelBuilder";
import { useModelBuilderChrome } from "../store/modelBuilderChrome";
import { useBuilderStore } from "../store/builderStore";
import { PANEL_IDS } from "../store/builderStore";

function CurrentPath() {
  const location = useLocation();
  return (
    <>
      <output data-testid="current-path">{location.pathname}</output>
      <output data-testid="current-search">{location.search}</output>
    </>
  );
}

function renderBuilder(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={[path]}>
      <QueryClientProvider client={qc}>
        <I18nContext.Provider value={en}>
          <Routes>
            <Route
              path="/tenants/:tenantId/projects/:projectId/models/:modelId"
              element={<ModelBuilder />}
            />
            <Route path="/" element={<div data-testid="explorer-route" />} />
          </Routes>
        </I18nContext.Provider>
      </QueryClientProvider>
      <CurrentPath />
    </MemoryRouter>,
  );
}

function setHeaderExpanded(expanded: boolean) {
  act(() => {
    if (useModelBuilderChrome.getState().headerExpanded !== expanded) {
      useModelBuilderChrome.getState().toggleHeader();
    }
  });
}

describe("ModelBuilder read-only page controls (Bug-5966)", () => {
  beforeEach(() => {
    hookModelArgs.dimensions.length = 0;
    hookModelArgs.measures.length = 0;
    hookModelArgs.hierarchies.length = 0;
    hookModelArgs.sources.length = 0;
    modelResult.data = {
      id: "model-1", display_name: "Model", status: "active", caller_can_author: true, deployed_version_id: null,
      deployed_version_number: null, last_saved_version_number: 1, last_deployed_at: null, canvas_layout: {},
    };
    modelResult.isLoading = false;
    modelResult.isError = false;
    modelResult.error = null;
    getDraftChanges.mockReset();
    getDraftChanges.mockImplementation(async (path: string) => {
      if (path !== "/api/v1/projects/project-1/models/model-1/pending-changes") {
        throw new Error(`Unexpected model read: ${path}`);
      }
      return {
        data: {
          unsaved: { base_version: 1, base_version_unavailable: false, diff: {} },
          saved_undeployed: { deployed_version: null, saved_version: 1, diff: {} },
        },
      };
    });
    projectResult.data.caller_can_author = true;
    projectResult.isError = false;
    projectResult.error = null;
    projectResult.isSuccess = true;
    projectResult.refetch.mockReset();
    act(() => useBuilderStore.getState().reset());
  });

  it("keeps the editor mounted while tables reload after a source change", () => {
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    const canvas = screen.getByTestId("canvas");
    expect(screen.getByTestId("model-setup-checklist")).toBeVisible();
    try {
      tables.isLoading = true;
      act(() => useBuilderStore.getState().openPanel("sources"));
      expect(screen.getByTestId("canvas")).toBe(canvas);
    } finally {
      tables.isLoading = false;
    }
  });

  it("opens the published catalogue and persona picker for a viewer without unscoped catalogue reads", async () => {
    modelResult.data.caller_can_author = false;
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    expect(await screen.findByText("Published model fields")).toBeInTheDocument();
    expect(screen.getByTestId("persona-picker")).toBeInTheDocument();
    expect(screen.queryByTestId("canvas")).toBeNull();
    expect(screen.queryByTestId("model-setup-checklist")).toBeNull();
    expect(screen.getByTestId("btn-save")).toBeDisabled();
    expect(hookModelArgs.dimensions.every((id) => id === "")).toBe(true);
    expect(hookModelArgs.measures.every((id) => id === "")).toBe(true);
    expect(hookModelArgs.hierarchies.every((id) => id === "")).toBe(true);
    expect(hookModelArgs.sources.every((id) => id === "")).toBe(true);
    expect(getDraftChanges).not.toHaveBeenCalled();
  });

  it.each(["aggregates", "pockets"])("explains why a viewer cannot open %s directly", async (panel) => {
    modelResult.data.caller_can_author = false;
    renderBuilder(`/tenants/acme/projects/project-1/models/model-1?panel=${panel}`);
    expect(await screen.findByText("Modeller access is required to open this panel.")).toBeVisible();
  });

  it.each([
    ["row-security", "Modeller access is required to open this panel.", "Row-security policy details"],
    ["connections", "Connections require modeller access to this project.", "Project connection details"],
  ] as const)("does not mount the %s panel for a viewer when opened directly", async (panel, message, content) => {
    modelResult.data.caller_can_author = false;
    projectResult.data.caller_can_author = false;
    renderBuilder(`/tenants/acme/projects/project-1/models/model-1?panel=${panel}`);
    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.queryByText(content)).toBeNull();
  });

  it("opens Row Security for a model-only modeller and refuses project Connections", async () => {
    projectResult.data.caller_can_author = false;
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?panel=row-security");
    expect(await screen.findByText("Row-security policy details")).toBeVisible();
    expect(screen.queryByTestId("model-setup-checklist")).toBeNull();

    act(() => useBuilderStore.getState().openPanel("connections"));
    expect(screen.getByText("Connections require modeller access to this project.")).toBeVisible();
    expect(screen.queryByText("Project connection details")).toBeNull();
  });

  it("keeps model access while explaining refusal of the project connections", async () => {
    projectResult.isSuccess = false;
    projectResult.isError = true;
    projectResult.error = { response: { status: 403 } };
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?panel=connections");
    expect(await screen.findByText("Connections require modeller access to this project.")).toBeVisible();
    expect(screen.getByTestId("canvas")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("offers a retry when project access could not be loaded from a Connections link", async () => {
    projectResult.isSuccess = false;
    projectResult.isError = true;
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?panel=connections");

    expect(await screen.findByText("Connections could not be loaded.")).toBeVisible();
    expect(screen.queryByText("Connections require modeller access to this project.")).toBeNull();
    expect(screen.queryByText("Project connection details")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(projectResult.refetch).toHaveBeenCalledOnce();
  });

  it("keeps an in-app Explorer exit while model metadata is loading", () => {
    modelResult.isLoading = true;
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    const exit = screen.getByTestId("model-builder-explorer-exit");
    expect(exit).toHaveAccessibleName("Explorer");
    fireEvent.click(exit);
    expect(screen.getByTestId("current-path")).toHaveTextContent("/");
    expect(screen.getByTestId("explorer-route")).toBeInTheDocument();
  });

  it.each([
    [403, /do not have access/i],
    [404, /could not be found/i],
    [503, /failed to load/i],
  ] as const)("explains model load status %i and offers retry only for transient failures", (status, message) => {
    modelResult.isError = true;
    modelResult.error = { response: { status } };
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(!!screen.queryByRole("button", { name: "Retry" })).toBe(status === 503);
  });

  it.each([false, true])( "keeps an in-app Explorer exit on failed model load, expanded=%s", (expanded) => {
    setHeaderExpanded(expanded);
    modelResult.data = undefined;
    modelResult.isError = true;
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    const exit = screen.getByTestId("model-builder-explorer-exit");
    expect(exit).toHaveAccessibleName("Explorer");
    fireEvent.click(exit);
    expect(screen.getByTestId("current-path")).toHaveTextContent("/");
    expect(screen.getByTestId("explorer-route")).toBeInTheDocument();
  });

  it("disables the model-enabled switch under ?readonly=1 (compact header, More menu)", () => {
    setHeaderExpanded(false);
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?readonly=1");
    expect(screen.queryByTestId("model-setup-checklist")).toBeNull();
    expect(screen.getByTestId("model-builder-header")).toHaveAttribute("data-variant", "compact");
    fireEvent.click(screen.getByTestId("btn-header-more"));
    expect(screen.getByRole("checkbox", { name: /model enabled/i })).toBeDisabled();
  });

  it("disables the model-enabled switch under ?readonly=1 (full header)", () => {
    setHeaderExpanded(true);
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?readonly=1");
    expect(screen.getByTestId("model-builder-header")).toHaveAttribute("data-variant", "full");
    expect(screen.getByRole("checkbox", { name: /model enabled/i })).toBeDisabled();
  });

  for (const expanded of [false, true]) {
    it(`gates Save and Deploy in the ${expanded ? "full" : "compact"} header`, () => {
      setHeaderExpanded(expanded);
      const { unmount } = renderBuilder("/tenants/acme/projects/project-1/models/model-1?readonly=1");
      expect(screen.getByTestId("btn-save")).toBeDisabled();
      expect(screen.queryByTestId("btn-deploy")).not.toBeInTheDocument();
      unmount();
      renderBuilder("/tenants/acme/projects/project-1/models/model-1");
      expect(screen.getByTestId("btn-save")).not.toBeDisabled();
      expect(screen.getByTestId("btn-deploy")).not.toBeDisabled();
    });
  }

  it("opens the issue list from the header warning count, switching to the Canvas tab first", () => {
    setHeaderExpanded(false);
    renderBuilder("/tenants/acme/projects/project-1/models/model-1");
    act(() => {
      useBuilderStore.getState().setValidationIssues([
        { id: "w1", severity: "warning", message: "Unjoined table" },
      ]);
      useBuilderStore.getState().setMiniTab("analytics");
    });
    fireEvent.click(screen.getByTestId("header-warning-count"));
    expect(useBuilderStore.getState().miniTab).toBe("canvas");
    expect(useBuilderStore.getState().validationExpanded).toBe(true);
  });

  it.each(PANEL_IDS)("routes ?panel=%s to its own Model Builder destination", async (panel) => {
    renderBuilder(`/tenants/acme/projects/project-1/models/model-1?panel=${panel}`);
    if (panel === "settings") {
      expect(await screen.findByTestId("settings-content")).toBeInTheDocument();
      return;
    }
    const aggregateTabs = ["refresh", "predictive"];
    expect(useBuilderStore.getState().activePanel).toBe(
      aggregateTabs.includes(panel) ? "aggregates" : panel,
    );
    if (panel === "connections") {
      expect(await screen.findByText("Project connection details")).toBeVisible();
    }
  });

  it("opens the dedicated conformed-dimensions panel from its deep link", async () => {
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?panel=conformed-dimensions");
    expect(await screen.findByTestId("conformed-dimensions-content")).toBeInTheDocument();
    expect(useBuilderStore.getState().activePanel).toBe("conformed-dimensions");
  });

  it("opens the query panel from a copied pivot link", () => {
    renderBuilder("/tenants/acme/projects/project-1/models/model-1?m=measure-1&tab=pivot");
    expect(useBuilderStore.getState().activePanel).toBe("measure-query");
  });

  it.each(["statistics", "lifecycle"] as const)(
    "routes legacy ?panel=%s deep link to the aggregates list tab and clears the param",
    (legacyPanel) => {
      act(() => useBuilderStore.getState().setAggregateTab("refresh"));
      renderBuilder(`/tenants/acme/projects/project-1/models/model-1?panel=${legacyPanel}`);
      expect(useBuilderStore.getState().activePanel).toBe("aggregates");
      expect(useBuilderStore.getState().aggregateTab).toBe("list");
      expect(screen.getByTestId("current-search")).toHaveTextContent("");
    },
  );
});
