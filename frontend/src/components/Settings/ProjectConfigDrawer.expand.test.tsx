/**
 * Project configuration drawer — expand / retract toggle, matching the model
 * builder drawers (Builder/Drawer.tsx, ModelConfigDrawer.tsx).
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));
vi.mock("../../auth/currentUser", () => ({ isTenantAdmin: () => true }));
vi.mock("../../api/hooks", () => ({ useTenantMe: () => ({ data: undefined }) }));
vi.mock("../HelpIconButton", () => ({ default: () => null }));
vi.mock("../Panels/ConnectionsPanel", () => ({
  default: () => <div data-testid="section-body">connections-stub</div>,
}));
vi.mock("./ProjectLLMScreen", () => ({ default: () => null }));
vi.mock("./BrandingPanel", () => ({ default: () => null }));
vi.mock("./CalendarSettingsPanel", () => ({ default: () => null }));
vi.mock("./DemoTenantPanel", () => ({ default: () => null }));
vi.mock("./ProjectAgentTabs", () => ({ default: () => null }));
vi.mock("../Admin/UsersAccessPanel", () => ({ default: () => null }));
vi.mock("../Admin/SecurityAuditPanel", () => ({ default: () => null }));
vi.mock("../Admin/SsoSettingsPanel", () => ({ default: () => null }));
vi.mock("../Admin/EmbedTokensPanel", () => ({ default: () => null }));
vi.mock("../../pages/AuditLog", () => ({ default: () => null }));
vi.mock("../../pages/Webhooks", () => ({ default: () => null }));
vi.mock("../../pages/GroupMappings", () => ({ default: () => null }));

import ProjectConfigDrawer from "./ProjectConfigDrawer";

const project = {
  id: "p1",
  slug: "demo",
  display_name: "Demo project",
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
};

describe("ProjectConfigDrawer expand / retract", () => {
  it("toggles between the default width and full width, keeping the open section", async () => {
    render(<ProjectConfigDrawer project={project} open onClose={() => undefined} />);
    const paper = document.querySelector(".MuiDrawer-paper") as HTMLElement;
    const frame = paper.firstElementChild as HTMLElement;
    expect(getComputedStyle(frame).width).toBe("820px");

    await userEvent.click(screen.getByRole("button", { name: "drawer.expandPanel" }));
    expect(getComputedStyle(frame).width).toBe("100vw");
    expect(screen.getByTestId("section-body")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "drawer.retractPanel" }));
    expect(getComputedStyle(frame).width).toBe("820px");
  });
});
