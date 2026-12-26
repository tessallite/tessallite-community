/**
 * Lane 9 / Lane 12.4 — the project Git panel is reachable from the live project
 * settings drawer (it had only been mounted on the unrouted TenantAdmin page).
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));
vi.mock("../../auth/currentUser", () => ({ isTenantAdmin: () => true }));
vi.mock("../../api/hooks", () => ({ useTenantMe: () => ({ data: undefined }) }));
vi.mock("../HelpIconButton", () => ({ default: () => null }));
vi.mock("../Panels/ConnectionsPanel", () => ({ default: () => <div>connections-stub</div> }));
vi.mock("./ProjectLLMScreen", () => ({ default: () => null }));
vi.mock("./BrandingPanel", () => ({ default: () => null }));
vi.mock("./DemoTenantPanel", () => ({ default: () => null }));
vi.mock("./ProjectAgentTabs", () => ({ default: () => null }));
vi.mock("../Admin/UsersAccessPanel", () => ({ default: () => null }));
vi.mock("../Admin/SecurityAuditPanel", () => ({ default: () => null }));
vi.mock("../Admin/SsoSettingsPanel", () => ({ default: () => null }));
vi.mock("../Admin/EmbedTokensPanel", () => ({ default: () => null }));
vi.mock("../../pages/AuditLog", () => ({ default: () => null }));
vi.mock("../../pages/Webhooks", () => ({ default: () => null }));
vi.mock("../../pages/GroupMappings", () => ({ default: () => null }));
vi.mock("../Admin/GitSettingsPanel", () => ({
  default: ({ projectId }: { projectId?: string }) => <div>git-panel-for-{projectId}</div>,
}));

import ProjectConfigDrawer from "./ProjectConfigDrawer";

const project = {
  id: "p1",
  slug: "demo",
  display_name: "Demo project",
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
};

describe("project settings drawer — Git", () => {
  it("opens the project's Git panel from the administration group", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <ProjectConfigDrawer project={project} open onClose={() => undefined} />
      </QueryClientProvider>,
    );
    await userEvent.click(screen.getByText("git.sectionTitle"));
    await waitFor(() => expect(screen.getByText("git-panel-for-p1")).toBeInTheDocument());
  });
});
