import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import DemoTenantPanel from "./DemoTenantPanel";

it("explains viewer access without offering administrator credentials", () => {
  render(<DemoTenantPanel />);
  expect(screen.getByText(/use sign in to demo/i)).toBeVisible();
  expect(screen.queryByText(/admin@demo\.com/i)).toBeNull();
  expect(screen.queryByRole("button", { name: /copy/i })).toBeNull();
  // Rebuilding the shared demo tenant belongs to System Administration.
  expect(screen.queryByRole("button", { name: "Reset demo tenant" })).toBeNull();
});
