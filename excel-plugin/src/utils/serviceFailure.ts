// Only stable service codes select a message. Never render validation
// records, database errors, or a nested detail as user-facing text.
function errorCode(body: unknown): unknown {
  if (!body || typeof body !== 'object') return undefined;
  const detail = 'detail' in body ? body.detail : undefined;
  const outer = body as Record<string, unknown>;
  const fields = (detail && typeof detail === 'object' ? detail : body) as Record<string, unknown>;
  return fields.error_code ?? fields.error_type ?? fields.code ?? outer.error_code ?? outer.error_type ?? outer.code;
}

export function classifyFailure(status: number, body: unknown) {
  switch (errorCode(body)) {
    case 'timeout': return 'timeout';
    case 'filter_member_limit': return 'filterMembers';
    case 'row_security_scope':
    case 'row_security_misconfigured': return 'rowSecurity';
    case 'DRILL_TIME_COMPARISON_HAS_NO_ROWS': return 'timeComparison';
    case 'DRILL_DIMENSION_MULTIPLIES_MEASURE':
    case 'DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE': return 'repeatedRows';
    case 'DRILL_DETAIL_COLUMN_NOT_PROJECTABLE':
    case 'DRILL_INTRINSIC_TABLE_UNRESOLVABLE':
    case 'DRILL_JOIN_PATH_REQUIRED':
    case 'DRILL_JOIN_PATH_UNRESOLVABLE': return 'drillDefinition';
    case 'DRILL_NO_COLUMN_AVAILABLE': return 'noColumns';
    case 'INVALID_HIERARCHY_ID':
    case 'HIERARCHY_NOT_DRILLABLE': return 'hierarchy';
    case 'STALE_CURSOR': return 'stale';
    case 'DRILL_MEASURE_NOT_DEPLOYED':
    case 'MODEL_NOT_DEPLOYED':
    case 'DEPLOYED_SNAPSHOT_INVALID': return 'deploy';
    case 'source_pool_exhausted': return 'busy';
    case 'composed_query_unsupported': return 'combination';
  }
  switch (status) {
    case 0:
    case 408:
    case 504: return 'timeout';
    case 400: return 'badRequest';
    case 401: return 'session';
    case 403: return 'denied';
    case 404: return 'missing';
    case 409: return 'deploy';
    case 413: return 'large';
    case 422: return 'invalid';
    case 429: return 'limit';
    case 502: return 'source';
    case 503: return 'busy';
    default: return status >= 500 ? 'server' : 'failed';
  }
}

// Preview warnings still arrive as prose. A prefix can select a reason,
// but no portion of the warning belongs in a worksheet or a toast.
export function previewReason(warning: unknown) {
  if (typeof warning !== 'string') return 'incomplete';
  if (warning.startsWith('Row-level security denied')) return 'denied';
  if (warning.startsWith('The query service is temporarily unavailable')) return 'busy';
  if (warning.startsWith('Preview is not supported for raw/advanced MDX')) return 'advanced';
  if (warning.startsWith('Definition unavailable in current governed scope')) return 'missing';
  // Report Builder placement of a published set resolved by the gateway.
  if (warning.startsWith('The gateway could not identify every list member')) return 'references';
  if (warning.startsWith('Access to this list is denied')) return 'forbidden';
  if (warning.startsWith('The list could not be evaluated')) return 'failed';
  if (warning.startsWith('The complete list membership could not be retrieved')) return 'truncated';
  if (warning.startsWith('A zone requires one flat dimension')) return 'zone';
  if (warning.startsWith('The zone filter cannot represent')) return 'member';
  return 'incomplete';
}

// Only the two counts of a member-limit refusal may reach the user.
export function filterMemberCounts(body: unknown): { selected: string; limit: string } {
  const { selected, limit } = (body as { detail: { selected: number; limit: number } }).detail;
  return { selected: selected.toLocaleString(), limit: limit.toLocaleString() };
}
