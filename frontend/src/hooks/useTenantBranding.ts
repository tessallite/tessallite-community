import { useQuery } from "@tanstack/react-query";
import { brandingApi } from "../api/client";
import { safeLocalGet } from "../utils/safeLocalStorage";

/** The signed-in tenant's branding (logo, app title), shared by every header. */
export function useTenantBranding() {
  const tenantId = safeLocalGet("tenant_id", "");
  return useQuery({
    queryKey: ["branding", tenantId],
    queryFn: () => brandingApi.get(tenantId),
    enabled: Boolean(tenantId),
    staleTime: 5 * 60_000,
  });
}
