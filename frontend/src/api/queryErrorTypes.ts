/**
 * Query-router typed `detail.error_type` -> translated lead line (F-003-12).
 *
 * One map for every query surface (SQL query panel, pivot), so a refusal reads
 * the same everywhere. The raw backend message (English, SQL-client parity)
 * stays as secondary detail.
 *
 * Bug-10506: the composed-answer runtime codes come from query-router
 * routes.py `_map_composite_execution_error`. The work-area
 * codes are temporary capacity/availability refusals (HTTP 503), so their
 * messages say to try again.
 *
 * Bug-10528: every error_type the query-router sends in a response body is
 * mapped here; queryErrorTypes.test.ts reads them from the router source and
 * fails when a new one has no message. Temporary refusals (timeout,
 * work area) say "Temporarily unavailable ... Try again"; the rest
 * say what to change or whom to ask.
 */
export const QUERY_ERROR_TYPE_KEYS: Record<string, string> = {
  no_aggregate_match: "errors.queryType.noAggregateMatch",
  feature_not_supported: "errors.queryType.featureNotSupported",
  cross_model_not_resolved: "errors.queryType.crossModelNotResolved",
  security_audit_failure: "errors.queryType.securityAuditFailure",
  runtime_database_unavailable: "errors.queryType.runtimeDatabaseUnavailable",
  runtime_workarea_capacity: "errors.queryType.runtimeWorkareaCapacity",
  runtime_workarea_cleanup: "errors.queryType.runtimeWorkareaCleanup",
  runtime_workarea_state: "errors.queryType.runtimeWorkareaState",
  composed_query_unsupported: "errors.queryType.composedQueryUnsupported",
  timeout: "errors.queryType.timeout",
  syntax_error: "errors.queryType.syntaxError",
  group_by_error: "errors.queryType.groupByError",
  no_model_relation: "errors.queryType.noModelRelation",
  field_compatibility: "errors.queryType.fieldCompatibility",
  freshness_unprovable: "errors.queryType.freshnessUnprovable",
  grouping_sets_requires_source: "errors.queryType.groupingSetsRequiresSource",
  grouping_sets_invalid: "errors.queryType.groupingSetsInvalid",
  grouping_sets_not_in_grain: "errors.queryType.groupingSetsNotInGrain",
  rls_cross_source_mapping: "errors.queryType.rlsCrossSourceMapping",
  row_security_misconfigured: "errors.queryType.rowSecurityMisconfigured",
  row_security_scope: "errors.queryType.rowSecurityScope",
  deployment_changed: "errors.queryType.deploymentChanged",
  deployed_snapshot_unavailable: "errors.queryType.deployedSnapshotUnavailable",
  binding_error: "errors.queryType.bindingError",
  measure_undefined_at_grain: "errors.queryType.measureUndefinedAtGrain",
  measures_not_available_by_dimensions: "errors.queryType.measuresNotAvailableByDimensions",
  result_too_large: "errors.queryType.resultTooLarge",
  filter_member_limit: "errors.queryType.filterMemberLimit",
  source_pool_exhausted: "errors.queryType.sourcePoolExhausted",
  query_planning_failed: "errors.queryType.queryPlanningFailed",
  query_parameter_invalid: "errors.queryType.queryParameterInvalid",
  invalid_between_bounds: "errors.queryType.invalidBetweenBounds",
  cross_source_unsupported: "errors.queryType.crossSourceUnsupported",
  no_source_resolvable: "errors.queryType.noSourceResolvable",
  kpi_evaluation_unavailable: "errors.queryType.kpiEvaluationUnavailable",
  kpi_statement_error: "errors.queryType.kpiStatementError",
  pocket_creator_access_revoked: "errors.queryType.pocketCreatorAccessRevoked",
};

/** The translation key for a typed query-router error body, if it has one. */
export function queryErrorTypeKey(detail: unknown): string | undefined {
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) return undefined;
  const errorType = (detail as Record<string, unknown>).error_type;
  return typeof errorType === "string" ? QUERY_ERROR_TYPE_KEYS[errorType] : undefined;
}
