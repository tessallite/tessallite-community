import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { alertsApi } from "../../../api/client";
import { useBuilderStore } from "../../../store/builderStore";
import { I18nContext, getMessages } from "../../../i18n";
import { useModelBuilderChrome } from "../../../store/modelBuilderChrome";
import { ConfirmProvider } from "../../Confirm";
import ModelBuilderHeader from "./ModelBuilderHeader";

vi.mock("../../../hooks/useTenantBranding", () => ({ useTenantBranding: () => ({ data: null }) }));
vi.mock("../MiniTabs", () => ({ default: () => <div /> }));
vi.mock("./ViewAsPicker", () => ({ default: () => <div /> }));
vi.mock("./ModelToolbarActions", () => ({
  ModelToolbarActions: ({ renderRest }: { renderRest: (a: { openVersions: () => void; openImportExport: () => void }) => React.ReactNode }) => <>{renderRest({ openVersions: vi.fn(), openImportExport: vi.fn() })}</>,
}));
vi.mock("../../HelpIconButton", () => ({ default: () => <button type="button">Help</button> }));
vi.mock("../NotificationBell", () => ({ default: ({ menuItem }: { menuItem?: boolean }) => menuItem ? <div role="menuitem">Notifications</div> : <button>Notifications</button> }));
vi.mock("../../EditionBadge", () => ({ default: () => <span>Edition</span> }));

function Location() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}{location.search}</output>;
}

const props = {
  projectId: "p1", modelId: "m1", projectSlug: "p", projectName: "Project", modelName: "Model",
  isDeployed: true, readOnly: false, modelEnabled: true, enabledTogglePending: false,
  onToggleEnabled: vi.fn(), onOpenSettings: vi.fn(),
};

function renderHeader() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/projects/p1/models/m1"]}>
      <I18nContext.Provider value={getMessages("en")}>
        <ConfirmProvider>
          <ModelBuilderHeader {...props} />
          <Location />
        </ConfirmProvider>
      </I18nContext.Provider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("compact header navigation", () => {
  beforeEach(() => {
    localStorage.setItem("user_role", "system_admin");
    useModelBuilderChrome.setState({ headerExpanded: false });
    vi.spyOn(alertsApi, "count").mockResolvedValue({ total: 3, filtered_total: 3 });
  });

  it.each([false, true])("returns to the owning project when expanded is %s", async (expanded) => {
    useModelBuilderChrome.setState({ headerExpanded: expanded });
    renderHeader();
    await userEvent.click(screen.getByLabelText("Back to project"));
    expect(screen.getByTestId("location")).toHaveTextContent("/?project=p1");
  });

  it("keeps the deployed model online unless the user confirms", async () => {
    renderHeader();
    async function requestDisable() {
      await userEvent.click(screen.getByTestId("btn-header-more"));
      await userEvent.click(await screen.findByTestId("menu-model-enabled"));
    }
    await requestDisable();
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(props.onToggleEnabled).not.toHaveBeenCalled();
    await requestDisable();
    await userEvent.click(await screen.findByRole("button", { name: "Disable model" }));
    expect(props.onToggleEnabled).toHaveBeenCalledWith(false);
  });

  it.each([false, true])("opens model health from the server alert count when expanded is %s", async (expanded) => {
    useModelBuilderChrome.setState({ headerExpanded: expanded });
    useBuilderStore.setState({ miniTab: "canvas" });
    renderHeader();
    const alerts = await screen.findByRole("button", { name: /Open model alerts: 3/i });
    await userEvent.click(alerts);
    expect(useBuilderStore.getState().miniTab).toBe("matrix");
  });

  it("lets Tab leave the compact More menu", async () => {
    const user = userEvent.setup();
    renderHeader();
    await user.click(screen.getByTestId("btn-header-more"));
    await screen.findByRole("menu");
    await user.keyboard("{Tab}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  });

  it("allows compact controls to wrap instead of clipping trailing actions (Bug-12408)", () => {
    renderHeader();
    const header = screen.getByTestId("model-builder-header");
    expect(header).toHaveStyle({ flexWrap: "wrap", flexShrink: "0", minHeight: "48px" });
    expect(getComputedStyle(header).overflow).not.toBe("hidden");
    expect(screen.getByTestId("btn-header-more")).toBeVisible();
    expect(screen.getByTestId("btn-header-toggle")).toBeVisible();
  });

  it("keeps admin destinations and locale/account controls in keyboard menu items", async () => {
    const user = userEvent.setup();
    renderHeader();
    await user.click(screen.getByTestId("btn-header-more"));
    await screen.findByRole("menu");
    expect(screen.getByTestId("menu-license")).toHaveRole("menuitem");
    expect(screen.getByTestId("menu-configuration")).toHaveRole("menuitem");
    expect(screen.getByRole("menuitem", { name: /select language/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /account/i })).toBeInTheDocument();

    await user.keyboard("{ArrowDown}");
    await waitFor(() => expect(document.activeElement).toHaveAttribute("role", "menuitem"));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    await user.click(screen.getByTestId("btn-header-more"));
    await user.click(screen.getByTestId("menu-license"));
    expect(screen.getByTestId("location")).toHaveTextContent("/system/license");
    await user.click(screen.getByTestId("btn-header-more"));
    await user.click(screen.getByTestId("menu-configuration"));
    expect(screen.getByTestId("location")).toHaveTextContent("/system/configuration");
  });
});
