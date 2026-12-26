/**
 * The demo tenant section of the project settings belongs to the built-in demo
 * tenant, for its administrator; no other tenant's administrator sees it.
 */
import { afterEach, describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const tenant = vi.hoisted(() => ({ isBuiltinDemo: false }));

vi.mock("../../i18n", () => ({ useT: () => (key: string) => key }));
afterEach(() => localStorage.removeItem("user_role"));
vi.mock("../../api/hooks", () => ({
  useTenantMe: () => ({ data: { slug: "demo", is_builtin_demo: tenant.isBuiltinDemo } }),
}));
vi.mock("../HelpIconButton", () => ({ default: () => null }));
vi.mock("../Panels/ConnectionsPanel", () => ({ default: () => null }));
vi.mock("./ProjectLLMScreen", () => ({ default: () => null }));
vi.mock("./ProjectAgentTabs", () => ({ default: () => null }));

import ProjectConfigDrawer from "./ProjectConfigDrawer";

const project = {
  id: "p1",
  slug: "project-demo",
  display_name: "Project Demo",
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
};

describe("project settings — demo tenant section", () => {
  it("is offered to the administrator of the built-in demo tenant", async () => {
    localStorage.setItem("user_role", "tenant_admin");
    tenant.isBuiltinDemo = true;
    render(<ProjectConfigDrawer project={project} open onClose={() => undefined} />);
    await userEvent.click(screen.getByText("projectNav.demoTenant"));
    expect(screen.getByText("demoTenant.workspaceDescription")).toBeVisible();
    expect(screen.queryByRole("button", { name: "demoReseed.button" })).toBeNull();
  });

  it.each([
    ["tenant_admin", false],
    ["viewer", true],
  ] as const)("is absent for %s with built-in marker %s", (role, marked) => {
    localStorage.setItem("user_role", role);
    tenant.isBuiltinDemo = marked;
    render(<ProjectConfigDrawer project={project} open onClose={() => undefined} />);
    expect(screen.queryByText("projectNav.demoTenant")).toBeNull();
    expect(screen.queryByText("demoTenant.workspaceDescription")).toBeNull();
  });
});
