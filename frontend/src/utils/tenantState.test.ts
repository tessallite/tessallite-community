import { describe, expect, it } from "vitest";
import type { Tenant } from "../api/types";
import { tenantStateSuffix } from "./tenantState";

const t = (key: string) => `<${key}>`;
const base: Tenant = {
  id: "1", slug: "acme", display_name: "Acme", is_active: true, created_at: "2026-09-23T00:00:00Z",
};

describe("tenantStateSuffix (Bug-10248)", () => {
  it("shows nothing for an active tenant", () => {
    expect(tenantStateSuffix(base, t)).toBe("");
  });
  it("shows disabled for a disabled tenant", () => {
    expect(tenantStateSuffix({ ...base, is_active: false }, t)).toBe("<systemAdmin.disabledSuffix>");
  });
  it("shows deletion incomplete, not disabled, when a deletion did not complete", () => {
    expect(
      tenantStateSuffix(
        { ...base, is_active: false, deletion_started_at: "2026-09-23T01:00:00Z" }, t,
      ),
    ).toBe("<systemAdmin.deletionIncompleteSuffix>");
  });
});
