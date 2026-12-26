"""Compose the query HTTP routes and preserve existing Python imports."""

import time as time

from fastapi import APIRouter
from fastapi import HTTPException as HTTPException

import shared.auth.project_access as _owner_auth_project_access  # noqa: F401 - tests use routes._owner_auth_project_access
import shared.db.session as _owner_db_session  # noqa: F401 - tests use routes._owner_db_session
import src.api.governed_query as _owner_api_governed_query  # noqa: F401 - tests use routes._owner_api_governed_query
import src.params.named_list_resolver as _owner_params_named_list_resolver  # noqa: F401 - tests use routes._owner_params_named_list_resolver
import src.routing.named_query_resolver as _owner_routing_named_query_resolver  # noqa: F401 - tests use routes._owner_routing_named_query_resolver
from shared.audit.logger import audit as audit
from shared.auth.middleware import (
    CurrentUser as CurrentUser,
    enforce_model_scope as enforce_model_scope,
)
from shared.config.settings import get_settings as _get_settings  # noqa: F401 - tests use routes._get_settings
from shared.connection_scope import resolve_endpoint_connection as resolve_endpoint_connection
from shared.db.models import Model as Model
from shared.db.runtime import write_execution_receipt as write_execution_receipt
from shared.db.runtime_workarea import (
    finalize_workarea_generations as finalize_workarea_generations,
)
from shared.metrics import (
    MODEL_BYTES_PROCESSED as MODEL_BYTES_PROCESSED,
    MODEL_QUERY_COUNT as MODEL_QUERY_COUNT,
    MODEL_ROWS_RETURNED as MODEL_ROWS_RETURNED,
    QUERY_ROUTED_COUNT as QUERY_ROUTED_COUNT,
)
from shared.middleware.internal_bypass import (
    is_internal_request_header as is_internal_request_header,
)
from shared.query_log_client_kinds import is_optimizer_workload as is_optimizer_workload
from shared.staleness_gate import artifact_overdue as artifact_overdue
from src.api.cached_result_origin import (
    _build_receipt_origin_evidence as _build_receipt_origin_evidence,
    _cache_origin_evidence as _cache_origin_evidence,
)
from src.api.catalogue_routes import (
    discover_members as discover_members,
    model_field_surface as model_field_surface,
    public_glossary_surface as public_glossary_surface,
)
from src.api.complex_query_execution import _execute_complex_in_parts as _execute_complex_in_parts
from src.api.composed_query import (
    _execute_independent_totals as _execute_independent_totals,
    _independent_total_requests as _independent_total_requests,
    _is_independent_totals_request as _is_independent_totals_request,
    _prepare_composed_request as _prepare_composed_request,
)
from src.api.composite_execution import (
    _composite_reason as _composite_reason,
    _execute_selected_composite_operands as _execute_selected_composite_operands,
    _execute_selected_row_aligned_program as _execute_selected_row_aligned_program,
    _map_composite_execution_error as _map_composite_execution_error,
)
from src.api.discover_members import (
    _DISCOVER_DISPLAY_ALIAS as _DISCOVER_DISPLAY_ALIAS,
    _EXECUTE_CAPTION_SUFFIX as _EXECUTE_CAPTION_SUFFIX,
    _augment_discover_with_display_column as _augment_discover_with_display_column,
    _augment_execute_with_caption_columns as _augment_execute_with_caption_columns,
    _execute_caption_columns as _execute_caption_columns,
    _flat_attribute_members as _flat_attribute_members,
    _handle_discover_members as _handle_discover_members,
    _log_discover_members_early_exit as _log_discover_members_early_exit,
    _member_ref_is_json_null as _member_ref_is_json_null,
    _wizard_member_ref as _wizard_member_ref,
)
from src.api.execute_routes import (
    _mcp_disclosure_result as _mcp_disclosure_result,
    execute_query as execute_query,
)
from src.api.field_compatibility import (
    _client_parse_error_detail as _client_parse_error_detail,
    _evaluate_bound_field_compatibility as _evaluate_bound_field_compatibility,
    _load_field_compatibility_metadata as _load_field_compatibility_metadata,
    request_preparation_memo as request_preparation_memo,
)
from src.api.field_surface import (
    _ai_bound_field_ids as _ai_bound_field_ids,
    _ai_bound_source_columns as _ai_bound_source_columns,
    _bound_hierarchy_ids as _bound_hierarchy_ids,
    _cached_field_surface as _cached_field_surface,
    _complex_sql_source_column_ids as _complex_sql_source_column_ids,
    _declared_target_surface as _declared_target_surface,
    _field_surface_cache as _field_surface_cache,
    _field_surface_from_bound as _field_surface_from_bound,
    _field_surface_lock_users as _field_surface_lock_users,
    _field_surface_locks as _field_surface_locks,
    _fields_over_invalid_attributes as _fields_over_invalid_attributes,
    _multi_fact_field_surface as _multi_fact_field_surface,
    _native_field_surface as _native_field_surface,
    _parse_model_personas as _parse_model_personas,
    persona_field_surface as persona_field_surface,
)
from src.api.field_surface_groups import FieldGrouping as FieldGrouping
from src.api.governed_query import (
    RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE as RLS_CROSS_SOURCE_MAPPING_ERROR_TYPE,
    _QUERY_PLANNING_FAILED_DETAIL as _QUERY_PLANNING_FAILED_DETAIL,
    _compatibility_hidden_access as _compatibility_hidden_access,
    _prepare_governed_query as _prepare_governed_query,
    _refuse_unprovable_freshness as _refuse_unprovable_freshness,
    _route_prepared_query as _route_prepared_query,
    _undefined_at_grain as _undefined_at_grain,
    _validate_cross_source_user_mapping_compatibility as _validate_cross_source_user_mapping_compatibility,
)
from src.api.kpi_table_query import (
    _detect_kpi_table as _detect_kpi_table,
    _handle_kpi_table_query as _handle_kpi_table_query,
)
from src.api.named_object_routes import (
    NAMED_OBJECT_MDX_ONLY as NAMED_OBJECT_MDX_ONLY,
    PARAMETER_SIGIL_BARE_COLLISION as PARAMETER_SIGIL_BARE_COLLISION,
    _DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL as _DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
    _bind_named_object_for_persona as _bind_named_object_for_persona,
    _build_deployed_named_objects as _build_deployed_named_objects,
    list_deployed_named_objects as list_deployed_named_objects,
)
from src.api.named_query_execution import (
    _current_named_query_artifact_types as _current_named_query_artifact_types,
    _execute_named_query_live as _execute_named_query_live,
    _handle_named_query_reference as _handle_named_query_reference,
    _persona_leaves_named_query_unchanged as _persona_leaves_named_query_unchanged,
    resolve_named_query_definition as resolve_named_query_definition,
)
from src.api.planning_routes import (
    explain_batch as explain_batch,
    explain_query as explain_query,
    validate_query as validate_query,
)
from src.api.pocket_refresh_identity import pocket_refresh_subject as pocket_refresh_subject
from src.api.qualified_grouping import _resolve_qualified_grouping as _resolve_qualified_grouping
from src.api.query_admin_routes import (
    _evict_model_caches as _evict_model_caches,
    evict_model_cache as evict_model_cache,
    list_query_rewrites as list_query_rewrites,
)
from src.api.query_admission import (
    _require_kpi_query_context as _require_kpi_query_context,
    _sqlglot_dialect as _sqlglot_dialect,
)
from src.api.query_cache import (
    _cache as _cache,
    configure_result_cache as configure_result_cache,
    has_volatile_semantics as has_volatile_semantics,
)
from src.api.query_contracts import (
    AggregateUsedInfo as AggregateUsedInfo,
    BatchExplainRequest as BatchExplainRequest,
    DENY_ALL_RULE_ID as DENY_ALL_RULE_ID,
    DiscoverMembersRequest as DiscoverMembersRequest,
    DiscoverMembersResponse as DiscoverMembersResponse,
    ExecuteRequest as ExecuteRequest,
    ExecuteResponse as ExecuteResponse,
    ExpectedDeploymentBinding as ExpectedDeploymentBinding,
    ExplainResponse as ExplainResponse,
    FieldSurface as FieldSurface,
    GovernedQueryPreparation as GovernedQueryPreparation,
    PipelineTrace as PipelineTrace,
    PocketUsedInfo as PocketUsedInfo,
    RequestedFreshnessSpec as RequestedFreshnessSpec,
    ResultFreshness as ResultFreshness,
    TargetSystemInfo as TargetSystemInfo,
    TraceStep as TraceStep,
    ValidateResponse as ValidateResponse,
    _composite_part_evidence as _composite_part_evidence,
    _security_rule_ids as _security_rule_ids,
)
from src.api.query_execution import _handle_execute as _handle_execute
from src.api.query_explain import _handle_explain as _handle_explain
from src.api.query_failure_log import (
    _background_tasks as _background_tasks,
    _check_failure_spike as _check_failure_spike,
    _dispatch_spike_alerts as _dispatch_spike_alerts,
    _failure_timestamps as _failure_timestamps,
    _last_spike_alert as _last_spike_alert,
    _log_preexec_failure as _log_preexec_failure,
    _log_query_failure as _log_query_failure,
    _preexec_error_type as _preexec_error_type,
)
from src.api.query_observation import (
    execute_deferred_observation as execute_deferred_observation,
    execute_with_observation as execute_with_observation,
)
from src.api.query_parameters import (
    _apply_grouping_sets as _apply_grouping_sets,
    _bind_query_parameters as _bind_query_parameters,
    _named_list_member_overrides as _named_list_member_overrides,
    _parse as _parse,
    _route_for_grouping_sets as _route_for_grouping_sets,
    _validate_force_route as _validate_force_route,
    _validate_grouping_sets as _validate_grouping_sets,
    grouping_marker_name as grouping_marker_name,
)
from src.api.query_result_freshness import (
    _artifact_schedule_overdue as _artifact_schedule_overdue,
    _cached_artifact_still_servable as _cached_artifact_still_servable,
    _cached_response_with_current_freshness as _cached_response_with_current_freshness,
    _latest_refresh_status as _latest_refresh_status,
    _refresh_failure_verdict as _refresh_failure_verdict,
    _result_freshness as _result_freshness,
)
from src.api.query_success_log import (
    _record_composite_operand_telemetry as _record_composite_operand_telemetry,
    _record_success_telemetry as _record_success_telemetry,
    counted_miss_reason as counted_miss_reason,
    record_query_cache_hit as record_query_cache_hit,
    record_query_success as record_query_success,
)
from src.api.query_trace import _build_trace as _build_trace
from src.api.query_validate import (
    _handle_validate as _handle_validate,
    _pocket_creator_refusal_response as _pocket_creator_refusal_response,
)
from src.api.result_column_roles import (
    _execute_dimension_types as _execute_dimension_types,
    execute_column_roles_and_period_types as execute_column_roles_and_period_types,
)
from src.api.routed_execution import (
    _collect_touched_source_ids as _collect_touched_source_ids,
    _resolve_query_source as _resolve_query_source,
    execute_routed_query as execute_routed_query,
)
from src.api.shared_member_execute import _conformed_member_domain as _conformed_member_domain
from src.api.source_error_classification import (
    _extract_missing_column_name as _extract_missing_column_name,
    _is_missing_column_error as _is_missing_column_error,
    _rls_column_disclosure_guard as _rls_column_disclosure_guard,
    _rls_scope_failure as _rls_scope_failure,
)
from src.composition.composite_receipt import (
    capture_complex_child_receipts as capture_complex_child_receipts,
)
from src.composition.row_aligned_runtime import (
    stage_and_combine_row_aligned_operands as stage_and_combine_row_aligned_operands,
)
from src.execution.dispatcher import (
    execute_on_connection as execute_on_connection,
    statement_timeout_seconds as statement_timeout_seconds,
)
from src.ir.logical_query import (
    ResultTooLargeError as ResultTooLargeError,
    RouteDecision as RouteDecision,
    UnsupportedComposedQueryError as UnsupportedComposedQueryError,
)
from src.logging.query_logger import (
    accept_split_pocket_credits as accept_split_pocket_credits,
    internal_split_execution as internal_split_execution,
    log_query_miss as log_query_miss,
    pending_split_pocket_credits as pending_split_pocket_credits,
)
from src.params.named_list_resolver import (
    invalidate_named_list_cache as invalidate_named_list_cache,
)
from src.rewrite.query_rewriter import (
    resolve_target_dialect_for_bound as resolve_target_dialect_for_bound,
    rewrite_for_source as rewrite_for_source,
)
from src.rewrite.source_sql import GROUPING_MARKER_PREFIX as GROUPING_MARKER_PREFIX
from src.routing.named_query_resolver import (
    invalidate_named_query_cache as invalidate_named_query_cache,
)
from src.routing.router import (
    _inject_security_where as _inject_security_where,
    route_query as route_query,
)
from src.security import Principal as Principal
from src.security.persona_gate import resolve_execution_persona as resolve_execution_persona
from src.semantic.output_measures import (
    bound_output_measures as bound_output_measures,
    measures_for_result as measures_for_result,
)
from src.semantic.snapshot_resolver import (
    SnapshotAuthority as SnapshotAuthority,
    ensure_deployed_query_execution_supported as ensure_deployed_query_execution_supported,
    resolve_deployed_shape as resolve_deployed_shape,
    resolve_ordinary_semantic_program_id as resolve_ordinary_semantic_program_id,
    resolve_ordinary_separate_group_composition as resolve_ordinary_separate_group_composition,
    resolve_selected_semantic_program as resolve_selected_semantic_program,
    scalar_total_has_composite as scalar_total_has_composite,
)

from src.api.catalogue_routes import router as catalogue_routes_router
from src.api.execute_routes import router as execute_routes_router
from src.api.named_object_routes import router as named_object_routes_router
from src.api.planning_routes import router as planning_routes_router
from src.api.query_admin_routes import router as query_admin_routes_router


router = APIRouter(tags=["query"])
router.include_router(execute_routes_router)
router.include_router(planning_routes_router)
router.include_router(catalogue_routes_router)
router.include_router(named_object_routes_router)
router.include_router(query_admin_routes_router)
