/**
 * Interpret the governed execute response; an empty result is not a denial.
 * COUNT(*) over a deny-all query can still return a row containing zero.
 */
export const ROW_SECURITY_DENY_ALL_RULE_ID = "__deny_all__";

export function securityRulesApplied(
  response: { security_rules_applied?: unknown } | null | undefined,
): string[] {
  const raw = response?.security_rules_applied;
  if (!Array.isArray(raw)) return [];
  return raw.filter((r): r is string => typeof r === "string" && r.length > 0);
}

export function rowSecurityDeniedAll(
  response: { security_rules_applied?: unknown } | null | undefined,
): boolean {
  return securityRulesApplied(response).includes(ROW_SECURITY_DENY_ALL_RULE_ID);
}
