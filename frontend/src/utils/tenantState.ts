import type { Tenant } from "../api/types";

type Translate = (key: string) => string;

// Bug-10248: a tenant whose deletion started and did not complete admits no
// work; it is shown as such, not as an ordinary disabled tenant.
export function tenantStateSuffix(tenant: Tenant, t: Translate): string {
  if (tenant.deletion_started_at) return t("systemAdmin.deletionIncompleteSuffix");
  return tenant.is_active ? "" : t("systemAdmin.disabledSuffix");
}
