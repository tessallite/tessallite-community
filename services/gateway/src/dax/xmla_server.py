"""
XMLA-over-HTTP server.

POST /xmla/{tenant_slug}
POST /xmla/ (server endpoint - tenant resolved from Catalog property)

Excel / Power BI Desktop connects to this endpoint using Analysis Services
XMLA protocol. The gateway:

  1. Parses the SOAP/XMLA envelope.
  2. DISCOVER requests  → returns synthetic MDSCHEMA rowsets from model metadata.
  3. EXECUTE requests   → extracts the DAX statement, translates to a
                          query-router call, and wraps the result as an
                          XMLA MDDataSet response.

Authentication:
  - Basic auth  (Excel / Power BI): Authorization: Basic base64(email:password)
    The gateway exchanges credentials for a JWT via model-service /auth/login.
  - Bearer JWT  (API clients):       Authorization: Bearer <jwt>
    The JWT is validated directly.

For server endpoint (/xmla/):
  - Tenant is resolved from Catalog property in XMLA Properties
  - DISCOVER_DATASOURCES and MDSCHEMA_CATALOGS list all accessible tenants

For tenant endpoint (/xmla/{tenant}):
  - Tenant is specified in URL path (Power BI / API style)
  - Kept for backwards compatibility
"""
from __future__ import annotations

from src.dax.mdx_statement import (
    _INFO_DISPLAY_TO_INTERNAL,
    _INFO_MEASURES,
    _MDX_PARSER_UNAVAILABLE,
    _mdx_declared_calc_measures,
    _mdx_measure_member_name,
    _mdx_measure_refs_any_form,
    _mdx_parsed_axis,
    _non_sql_measure_test,
    _parse_mdx_without_comments,
    _apply_mathematical_routes,
    _routed_mathematical_members,
    _sql_measure_set,
)
from src.dax.mdx_literals import _correlated_filter_sql, _where_literal
from src.dax.mdx_literals import _is_integer_type as _is_integer_type
from src.dax.mdx_slicer_filters import (
    _CORRELATED_FILTER_KEY,
    _excluded_member_selection,
    _RANGE_PREFIX,
    _RANGE_SEP,
    _bracket_text,
    _correlated_filter_entries,
    _iter_mdx_filter_calls,
    _keys_or_caption_window,
    _mdx_extract_where_filters,
    _member_range_pairs,
    _only_date_range_filter_calls,
    _plain_name,
    _range_left_window,
    _resolve_filter_set_dimension,
    _resolve_hierarchy_dimension_name,
    apply_children_restrictions,
    assert_no_axis_navigation,
    assert_no_unapplied_navigation,
    restricts_by_children,
    split_slicer_by_hierarchy,
    subselect_axis_population,
    _resolve_label_filter_dim,
    _segment_windows,
)

import asyncio
import contextvars
import copy
import functools
import gzip
import hashlib
import json
import logging
import os
import re
from decimal import Decimal, InvalidOperation
# threading import removed: Bug-6937 — the inflight-task registry is
# guarded by asyncio.Lock (correct for single-threaded event loop),
# not threading.Lock (wrong primitive for asyncio concurrency).
import time as _time
import uuid
import zlib
from collections import Counter
from collections.abc import Awaitable, Collection, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import product
from typing import Any, Callable, Literal, Optional
from urllib.parse import unquote, urlsplit, urlunsplit
from defusedxml import DefusedXmlException, ElementTree as ET

from shared.middleware.client_disconnect import run_until_disconnect

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from shared.config.bootstrap import system_snapshot_get
from src.dax.member_uname import member_key_identity
from shared.config.settings import get_settings as _get_settings
from shared.connector_qualify import quote_identifier as _qi
from shared.connector_qualify import quote_literal as _ql
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
from shared.security.execute_contract import execute_response_denied_all
from shared.security.persona_resolver import PERSONA_CHOICE_REQUIRED_DETAIL
from shared.webhooks.redact import scrub_url_from_text
from shared.typed_member_ref import decode_member_key_token, encode_member_key_token
from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map as _build_hierarchy_dimension_map
from shared.semantic.hierarchy_resolver import effective_member_caption
from src.auth.base import (
    SessionValidationUnavailable,
    TokenPayload,
    validate_session_upstream,
    verify_jwt_token,
)
from src.dax import member_cache, schema_dmv
from src.trust_metadata import model_trust
from src.dax import session_calc_members, session_cube_names, session_cubes, session_store, windows_auth
from src.dax.catalog_naming import (
    CATALOG_PART_SEPARATOR,
    AmbiguousCatalogError,
    build_catalog_name,
    catalog_views,
)
from src.dax.cube_model import (
    HIERARCHY_GROUP_UNIQUE_NAME,
    STANDALONE_GROUP_NAME,
    STANDALONE_GROUP_UNIQUE_NAME,
    TIME_GROUP_NAME,
    TIME_GROUP_UNIQUE_NAME,
    build_cube_dimensions,
    dimension_unique_name_for,
    field_list_grouping_enabled,
    hierarchy_unique_name_for,
    internal_hierarchy_unique_name_for,
    is_standalone_attribute,
    is_time_group_member,
    mdx_hierarchy_head as _mdx_hierarchy_head,
    model_field_name_from_reference,
    qualify_hierarchy_names,
    rename_hierarchy_heads,
    wire_hierarchy_map,
)
from src.dax.adapter import XmlaAdapter
from src.dax import xmla_capture
from src.dax.kpi_member_functions import (
    GovernedKPIEvaluationError,
    find_kpi_member_functions,
    is_kpi_support_name,
    is_legacy_kpi_name,
    is_ordinary_measure_address,
    measure_address,
    is_reserved_measure_name,
    kpi_function_column,
    kpi_member_call,
    kpi_member_function_spans,
    kpi_native,
    measure_member_reference,
    ordinary_measure_addresses,
    ordinary_measure_catalogue,
    require_kpi_evaluation,
    kpi_property_value,
    resolve_kpi_member,
    resolve_kpi_property_expr,
    rewrite_ordinary_measure_addresses,
)
from src.dax.dax_ast import classify as _dax_classify, comment_free_dax, field_reference_names
from src.dax.dax_plan import plan_dax_batch, plan_dax_bindings
from src.dax.drillthrough_handler import handle_drillthrough
from src.dax.subtotal_engine import (
    select_non_detail_rows,
    RollupGrainBudgetExceeded, SEMI_ADDITIVE_AGG, row_grain_requires_dimension, gateway_measure_agg,
    _is_all_reference,
)
from shared.aggregate_quantiles import aggregate_sql
from src.dax.kpi_persona_filter import (
    filter_kpis_for_native_xmla,
)
from src.dax.mdx_validators import (
    check_unsupported_mdx_constructs as _check_unsupported_mdx_constructs,
    named_set_reference_candidates,
    unknown_axis_set_names,
)
from src.dax.mdschema import (
    FlatMemberLookup,
    _escape_mdx_bracket as _escape_mdx_bracket_name,
    build_discover_response,
    kpi_goal_static_value,
    kpi_support_catalogue,
    kpi_support_measures,
    resolve_discover_member_caption,
)
from src.dax.tabular_csdl import csdl_document
from src.dax.tabular_model import build_tabular_model, dax_rowset, tmschema_rowset
from src.dax.member_uname import (
    AmbiguousMemberKeyPath,
    CalculatedGroupKey,
    LegacyMemberIndex,
    UnresolvedMemberKeyPath,
    canonical_member_uname,
    first_bracket_body,
    member_key_path_identity,
    member_key_paths_equal,
    member_uname_typed_key_mask,
    parse_member_uname,
    qualify_member_uname,
    synthetic_all_member_uname,
)
from src.dax.mdx_execute import _CELL_XML_RE, _NON_NIL_VALUE_RE
from src.dax.mdx_execute import membership_preserving_set_operand
from src.dax.mdx_execute import CellError, normalize_declared_member_rows, build_real_execute_response
from src.dax.mdx_execute import calc_hierarchy_level_dims as _calc_hierarchy_level_dims
from src.dax.mdx_statement import _mdx_strip_literals_and_comments
from src.dax.mdx_filter_tree import (
    answer_filter_tree,
    default_current_member_children,
    match_filter_tree_statement,
)
from src.dax.mdx_member_metadata import (
    IncompleteMemberRead,
    load_member_metadata,
    member_domain_from_clause,
    member_metadata_probe_targets,
)
from shared.saved_query import saved_query_over_model
from shared.named_list_members import require_complete_list_result
from src.dax.mdx_value_filter_sets import (
    RankedParentBudget,
    has_nested_value_filters,
    has_value_filter_sets,
    resolve_nested_value_filters,
    resolve_plain_generate,
    resolve_value_filter_sets,
)
from src.dax.mdx_timeline_bounds import (
    FIRST_MEMBER_COLUMN,
    LAST_MEMBER_COLUMN,
    MemberBoundsAnswer,
    answer_timeline_bounds,
    match_timeline_bounds_statement,
    member_bounds_sql,
    member_request_field,
)
from src.dax.mdx_member_in_set import answer_member_in_set, match_member_in_set
from src.dax.mdx_statement_sets import (
    MemberCanonicalizer,
    _tuple_members,
    has_statement_sets,
    member_identity,
    resolve_statement_sets,
    resolve_subselect_conditionals,
)
from src.dax.mdx_drill_sets import refuse_unread_drills
from src.dax.mdx_ranked_sets import ValuesOf, has_ranked_sets, rank_count_by_cell, reduce_ranked_sets
from src.dax.mdx_filter_limit import require_mdx_filter_member_limit
from src.dax.mdx_set_functions import (
    SLICER_TRANSLATED_FUNCS as _SLICER_TRANSLATED_FUNCS,
    SetEvaluator,
    _as_set,
    _enumerated_tuples,
    crossed_sets,
    _slicer_references_member,
    answer_all_member_axis_sets,
    both_axes_are_lists,
    all_member_population_statement,
    has_all_member_axis_sets,
    hierarchy_on_two_axes,
    plan_nested_level_sets,
    refuse_lost_totals,
    has_set_position_functions,
    declared_members,
    drop_member_declarations,
    has_set_valued_slicer,
    reduce_set_position_functions,
    reduce_set_slicers,
    write_out_joined_sets,
    written_points,
)
from shared.semantic.mdx_named_set_references import named_set_reference_name
from src.dax.ts_mdx_parser import (
    MDXParserUnavailableError,
    MdxNode,
    ParsedMDX,
    SessionCubeStatement,
    embedded_expressions,
    expression_references,
    fits_statement_cache,
    parse_mdx as parse_mdx_statement,
    parse_mdx_calc_expression,
    parse_mdx_expression,
    parse_session_member_statement,
    parse_session_cube_statement,
    parse_session_cube_drop,
    statement_axis_nodes,
    decode_mdx_string,
    encode_for_reference,
    encode_mdx_string_body,
    statement_expression_nodes,
    statement_parse_scope,
    statement_references,
    is_refresh_cube_statement,
)
from src.router_client import (
    bound_join_key_fields,
    source_orders_text_ignoring_case,
    xmla_catalog_fact_group,
    xmla_query_scope,
    query_scope_cache_identity,
    GatewayQueryAdmissionUnavailable,
    GatewayQueryRateLimitExceeded,
    QueryByteCeilingExceeded,
    _query_byte_ceiling,
    _xmla_transport_response_byte_limit,
    QueryRouterError,
    admitted_query_bearer,
    check_gateway_query_ingress,
    evaluate_kpi_batch,
    evaluate_kpi_governed,
    execute_query,
    get_model_dimensions,
    get_model_fact_group_views,
    fact_group_view_client,
    get_model_field_surface,
    dimensions_from_field_surface,
    get_model_hierarchies,
    get_hierarchy_preview,
    get_model_kpis,
    get_kpi_catalogue_freshness,
    model_cache_generation,
    get_model_measures,
    get_model_named_sets,
    get_model_parameters,
    ModelParameterAdmissionError,
    get_model_personas,
    get_deployed_named_queries,
    NamedQueryVisibilityUnavailable,
    get_dimension_members,
    governed_error_detail,
    list_all_models_for_tenant as _list_all_models_for_tenant,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# A request for one named model may use a listing as a lookup hint. The
# model-service's live identity is checked before any result is served from it.
_listing_is_hint = contextvars.ContextVar(
    "xmla_listing_is_hint", default=False,
)


async def list_all_models_for_tenant(
    tenant_slug: str, jwt_token: str,
) -> list[dict[str, Any]]:
    """XMLA membership follows live deployment and access on catalogue reads.

    The shared listing's burst cache can predate an import or deploy. Catalogue
    enumeration and handshakes use a fresh owner read. Queries and repeated
    measure, member and KPI rowsets use the bounded listing as a lookup hint,
    validated against the model service's current deployment before it is used.
    """
    return await _list_all_models_for_tenant(
        tenant_slug, jwt_token, use_cache=_listing_is_hint.get(),
    )


list_models_for_tenant = list_all_models_for_tenant


class XmlaScopeConflictError(ValueError):
    """Declared connection identity conflicts with the requested catalogue."""


def _url_query_scope(request: Request) -> dict[str, Any]:
    """Parse declared IDs only; eligibility and coverage remain upstream."""
    params = request.query_params
    if not any(key in params for key in (
        "model_id", "persona_id", "fact_group_id", "model_persona", "model_fact_group",
    )):
        return {}

    def identity(value: str) -> str:
        try:
            return str(uuid.UUID(value))
        except (ValueError, TypeError, AttributeError) as exc:
            raise XmlaScopeConflictError("Connection scope requires declared IDs.") from exc

    def single(key: str) -> str | None:
        values = {identity(value) for value in params.getlist(key)}
        if len(values) > 1:
            raise XmlaScopeConflictError("Conflicting connection scope IDs.")
        return next(iter(values), None)

    def choices(key: str) -> dict[str, str]:
        result = {}
        for value in params.getlist(key):
            model, sep, choice = value.partition(":")
            if not sep:
                raise XmlaScopeConflictError("Invalid per-model connection choice.")
            model, choice = identity(model), identity(choice)
            if model in result and result[model] != choice:
                raise XmlaScopeConflictError("Conflicting per-model connection choices.")
            result[model] = choice
        return result

    model, persona, group = (single(key) for key in ("model_id", "persona_id", "fact_group_id"))
    if (persona or group) and not model:
        raise XmlaScopeConflictError("A home persona/group requires its declared model ID.")
    personas, groups = choices("model_persona"), choices("model_fact_group")
    for selected, mapping in ((persona, personas), (group, groups)):
        if selected and model in mapping and mapping[model] != selected:
            raise XmlaScopeConflictError("Conflicting home and per-model connection choices.")
    if persona:
        personas[model] = persona
    return {
        **({"model_id": model} if model else {}),
        **({"persona_id": persona} if persona else {}),
        **({"fact_group_id": group} if group else {}),
        **({"model_personas": personas} if personas else {}),
        **({"model_fact_groups": groups} if groups else {}),
    }


async def _apply_catalog_scope(
    model_id, project_id, persona, deployed_version_id, tenant_slug, jwt_token,
):
    scope = xmla_query_scope.get()
    group = xmla_catalog_fact_group.get()
    if group and model_id:
        # The catalogue names a fact group: it is the connection's group. An
        # address that names another group is refused.
        if scope.get("fact_group_id") not in (None, group):
            raise XmlaScopeConflictError("Connection fact group does not match the requested catalogue.")
        scope = {**scope, "model_id": scope.get("model_id") or model_id, "fact_group_id": group}
        xmla_query_scope.set(scope)
    if not scope:
        return model_id, project_id, persona, deployed_version_id
    if not model_id or (scope.get("model_id") and scope["model_id"] != model_id):
        raise XmlaScopeConflictError("Connection model does not match the requested catalogue.")
    requested_persona = (scope.get("model_personas") or {}).get(model_id)
    if persona and requested_persona and str(persona.get("id")) != requested_persona:
        raise XmlaScopeConflictError("Connection persona does not match the requested catalogue.")
    if requested_persona and not persona:
        personas = await get_model_personas(model_id, tenant_slug, jwt_token, project_id=project_id)
        persona = next((p for p in personas if str(p.get("id")) == requested_persona), None)
        if persona is None:
            raise XmlaScopeConflictError("The declared persona is unavailable for this model.")
    if not deployed_version_id:
        raise XmlaScopeConflictError("The connection's current deployed model is unavailable.")
    # Store no grant or policy. The live owner resolved this version; cache hits
    # and metadata requests must use it, not a previous connection deployment.
    xmla_query_scope.set({
        **scope,
        **({"persona_id": str(persona["id"]),
            "model_personas": {**scope.get("model_personas", {}), model_id: str(persona["id"])}}
           if persona and model_id == scope.get("model_id") else {}),
        "deployed_versions": {**scope.get("deployed_versions", {}), model_id: str(deployed_version_id)},
    })
    return model_id, project_id, persona, deployed_version_id


class XmlaMetadataUnavailableError(RuntimeError):
    """Required model metadata could not be loaded for an XMLA response."""


class _CalculationContextRefused(ValueError):
    """The governed inputs are insufficient to complete a calculation."""


class _UnsupportedReference(_CalculationContextRefused):
    """A member reference that the report filter makes ambiguous; the text is for the user."""


def _metadata_unavailable_fault(message: str | None = None) -> Response:
    """Keep the fault explicit while allowing MSOLAP to report and recover."""
    return _soap_fault(
        message or (
            "Model metadata is temporarily unavailable. Retry the request; "
            "Tessallite did not return an incomplete catalogue."
        ),
        "Server",
        status_code=200,
        headers={"Retry-After": "1"},
    )


def _discovery_httpx():
    """``httpx`` module, imported lazily (this file's convention for it)."""
    import httpx as _httpx

    return _httpx


def _model_access_fault(response) -> Response:
    detail = governed_error_detail(response) or "You do not have access to this model."
    if detail == PERSONA_CHOICE_REQUIRED_DETAIL:
        detail += (
            ". Select a persona-specific catalogue from catalogue discovery "
            "and reconnect using that catalogue name."
        )
    return _soap_fault(scrub_url_from_text(detail), "Client", status_code=403)


def _xmla_request_error(exc: Exception) -> Response:
    if isinstance(exc, XmlaMetadataUnavailableError):
        return _metadata_unavailable_fault()
    if isinstance(exc, _UnsupportedReference):
        return _soap_fault(str(exc), "Client")
    if isinstance(exc, _CalculationContextRefused):
        logger.warning("Calculated-member re-query refused", exc_info=exc)
        return _soap_fault(
            "The calculated-member re-query could not complete. Check the calculation's member references and retry.",
            "Server",
        )
    if isinstance(exc, GovernedKPIEvaluationError):
        return _soap_fault(scrub_url_from_text(str(exc)), "Server")
    if isinstance(exc, MDXParserUnavailableError):
        return _soap_fault(_MDX_PARSER_UNAVAILABLE, "Server")
    if isinstance(exc, QueryRouterError):
        return _router_error_fault(exc)
    httpx = _discovery_httpx()
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code == 401:
            return _downstream_authentication_fault()
        if exc.response.status_code == 403:
            return _model_access_fault(exc.response)
    if isinstance(exc, httpx.TimeoutException):
        logger.warning("XMLA upstream request timed out", exc_info=exc)
        return _soap_fault("The XMLA request timed out. Retry the request.", "Server")
    reference = uuid.uuid4().hex
    logger.error("Unexpected XMLA request failure (reference %s)", reference, exc_info=exc)
    return _soap_fault(
        f"Tessallite could not complete the XMLA request. Reference {reference}.",
        "Server",
    )


def _downstream_authentication_fault() -> Response:
    return _soap_fault(
        "Authentication required.", "Client", status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Analysis Services"'},
    )


def _named_set_conflict_fault(catalog: str, response) -> Response:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("detail") == NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL:
        return _soap_fault(
            "The deployed model changed while reading the named-set catalogue. Retry the request.",
            "Server", status_code=409,
        )
    return _soap_fault(_deployed_snapshot_fault_message(catalog), "Server")


def _named_set_catalogue_unavailable_fault() -> Response:
    return _metadata_unavailable_fault(
        "The saved named-set catalogue is temporarily unavailable. Retry the request.",
    )


def _unresolved_named_set_fault(name: str) -> Response:
    return _soap_fault(f"The set {name} is not defined in this statement or in the model.", "Client")


def _written_set_name(statement: str, identity: str) -> str:
    """Spell a set name as the statement writes it; stored identities are lowercase."""
    for reference in statement_references(statement):
        if named_set_reference_name(reference) == identity:
            node = reference.node
            return node.segments[0].text if node.kind == "ref" else node.text
    return identity


def _deployed_snapshot_fault_message(catalog: str) -> str:
    """One wording for the Bug-8384 DEPLOYED_SNAPSHOT_INVALID fault.

    Shared by the Discover and Execute handlers so the two BI surfaces cannot
    describe the same broken state differently. Deliberately does not enumerate
    which metadata family failed — the same 409 is reachable from the named-set
    and KPI fetches on three different request types, and the actionable half is
    the same in every case.
    """
    return (
        "DEPLOYED_SNAPSHOT_INVALID: the deployed model snapshot for catalog "
        f"'{catalog}' is missing or malformed, so this model cannot be served. "
        "Redeploy the model."
    )


_SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
_XMLA_NS = "urn:schemas-microsoft-com:xml-analysis"
_CONTENT_TYPE = "text/xml; charset=utf-8"

# The HTTP request's Accept-Encoding. None marks an intermediate reply inside
# the gateway. An empty string is an uncompressed HTTP reply.
_accept_encoding: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "xmla_accept_encoding", default=""
)

_resolved_catalogue_views: contextvars.ContextVar[
    dict[tuple[str, ...], tuple[list[dict[str, Any]], dict]] | None
] = contextvars.ContextVar("xmla_resolved_catalogue_views", default=None)

# Bug-10927: the private grouping view whose member names this Execute answers
# in the SSAS form. Set by the top-level statement only; the gateway's own
# nested statements read their answers in the canonical form.
_session_view_names: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "xmla_session_view_names", default=None
)

# Execute keeps governed model names internally and restores wire addresses
# in responses, including the member sets consumed by a parent Execute.
_ordinary_measure_addresses: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "xmla_ordinary_measure_addresses", default={},
)

# Saved member selections a client request has verified in the governed member
# domain, shared with the statements this gateway runs for that request. The
# domain is the request's cube for its caller, so a nested run never reads the
# same selection again.
_verified_member_selections: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "xmla_verified_member_selections", default=None,
)

# Responses smaller than this (bytes) are not worth compressing — the gzip
# header overhead can make tiny payloads larger, and the CPU is wasted.
_COMPRESS_MIN_BYTES = 512

_XMLA_TRUST_LOOKUP_TIMEOUT_SECONDS = float(
    os.environ.get("XMLA_TRUST_LOOKUP_TIMEOUT_SECONDS", "0.5")
)

# Bug-8048: name of the Tessallite DRILLTHROUGH keyset-pagination extension.
# Used for BOTH the inbound Execute PropertyList entry and the outbound
# continuation element, so request and response never drift apart. The XMLA
# spec allows provider-specific properties; clients that do not know this one
# never send it and therefore never receive it back.
_DRILLTHROUGH_CURSOR_PROPERTY = "DrillthroughCursor"

# Bug-6945: collision-safe sentinel for timeline range filters.
# The previous ``__BETWEEN__<start>__<end>`` encoding used ``__`` as both
# prefix and separator, so member keys containing ``__`` (e.g. ``FY__2024``)
# were misparsed by ``bv.split("__")``.  A null byte cannot appear in
# XML/SOAP member-key strings, making ``\x00`` a collision-proof delimiter.

# Bug-10865/Bug-10866: a selection whose members are tied together across the
# level columns of one hierarchy (December 2023 and January 2024; all of 2023
# and January 2024; November 2023 to February 2024) cannot be written as one
# list per column. It travels in the same filter mapping under this reserved
# name, which no dimension can have, so every copy and merge of the mapping
# carries it. Each value is a JSON entry: ``{"any": [[[dim, key], ...], ...]}``
# is an OR of per-member conditions, ``{"range": {"dims", "start", "end"}}`` a
# range over several level columns. A range may also carry ``"end_exclusive"``
# (the end is not part of the range) and ``"ordered"`` (the producer proved the
# fields sort in member order): the date range of an Excel Timeline, which is
# written ``>= start AND < end`` over a date field. Entries are AND-ed with
# each other and with the per-column lists. ``{"full_level": dim}``
# retains an unrestricted level in the governed bind, and
# ``{"not_any": [[[dim, key], ...], ...]}`` leaves the listed members out.




def _correlated_entry_dimensions(entry: dict[str, Any]) -> list[str]:
    if "full_level" in entry:
        return [entry["full_level"]]
    if "range" in entry:
        return list(entry["range"]["dims"])
    names: list[str] = []
    for alternative in entry.get("any", entry.get("not_any")):
        for dim, _key in alternative:
            if dim not in names:
                names.append(dim)
    return names


def _member_filter_dimensions(filters: dict[str, list[str]] | None) -> set[str]:
    """Every dimension a member filter mapping restricts."""
    names = {name for name in (filters or {}) if name != _CORRELATED_FILTER_KEY}
    for entry in _correlated_filter_entries(filters):
        if "full_level" not in entry:
            names.update(_correlated_entry_dimensions(entry))
    return names


def _replace_member_filter_coordinates(
    filters: dict[str, list[str]], replaced: set[str],
) -> dict[str, list[str]]:
    """Lift report coordinates structurally, retaining independent tuple pins."""
    replaced = {name.casefold() for name in replaced}
    result = {name: list(values) for name, values in filters.items()
              if name != _CORRELATED_FILTER_KEY and name.casefold() not in replaced}
    entries = []
    for entry in _correlated_filter_entries(filters):
        dimensions = {name.casefold() for name in _correlated_entry_dimensions(entry)}
        if "full_level" in entry or not dimensions.intersection(replaced):
            entries.append(json.dumps(entry))
        elif "any" in entry:
            alternatives = [[[dim, key] for dim, key in alternative if dim.casefold() not in replaced]
                            for alternative in entry["any"]]
            # An empty alternative is TRUE; an empty set of alternatives is FALSE.
            if not any(not alternative for alternative in alternatives):
                entries.append(json.dumps({"any": alternatives}))
        elif not dimensions.issubset(replaced):
            raise ValueError("A reference cannot replace only part of a correlated member range or exclusion.")
    if entries:
        result[_CORRELATED_FILTER_KEY] = entries
    return result


def _levels_shown_by_other_fields(
    axes: str, hierarchy_level_dims: dict[str, list[str]], read: Callable[[str], list[str]],
) -> dict[str, set[str]]:
    """The columns of each hierarchy that only another field or hierarchy shows on the axes."""
    shown: list[tuple[set[str], set[str]]] = []
    for reference in expression_references(axes):
        node = reference.node
        names = {segment.text.casefold() for segment in node.segments[:2] if segment.kind == "name"}
        # The All member shows no column.
        if node.kind == "ref" and names and "measures" not in names and parse_member_uname(node.text)[2] != "all":
            shown.append((names, set(read(node.text))))
    result = {}
    for name, levels in hierarchy_level_dims.items():
        own = set().union(*(columns for names, columns in shown if name.casefold() in names))
        others = set().union(*(columns for names, columns in shown if name.casefold() not in names))
        # A shown level carries the levels above it.
        own.update(levels[:max((index for index, level in enumerate(levels) if level in own), default=-1) + 1])
        if foreign := (others - own).intersection(levels):
            result[name.casefold()] = foreign
    return result


def _slicer_beside_hierarchies(
    where_expr: str, hierarchies: list[tuple[str, str]], replaced: Collection[str],
    names: str, read: Callable[[str], dict[str, list[str]]],
) -> dict[str, list[str]]:
    """The slicer that stays when a calculation moves to other members of its hierarchies.

    Those members replace what the slicer selects through the same hierarchy.
    ``replaced`` holds the columns of the hierarchies; a slicer on another field
    of such a column stays. ``read`` turns slicer text into filters.
    """
    own, others, unsplit = split_slicer_by_hierarchy(where_expr, hierarchies)
    if not own:
        return read(where_expr)
    columns = {name.casefold() for name in replaced}
    if any(name.casefold() in columns for member in unsplit for name in _member_filter_dimensions(read(member.text))):
        hierarchy = hierarchies[0][1]
        raise _UnsupportedReference(
            f"{names} refers to a member of {hierarchy}, and the report filter ties that hierarchy to another "
            "field of the same column. The filter on the other field cannot be told apart. "
            "Filter the two fields separately."
        )
    kept = _replace_member_filter_coordinates(read(own), columns)
    _merge_mdx_member_filter_scope(kept, read(others), context="reference slicer")
    return kept


def _member_domain_filters(
    subselect: dict[str, list[str]], hierarchy_dims: set[str],
) -> dict[str, list[str]]:
    # Project subcube selections onto this hierarchy. The other coordinates
    # affect cells but cannot remove members from this hierarchy's domain.
    return _replace_member_filter_coordinates(
        subselect, _member_filter_dimensions(subselect) - hierarchy_dims,
    )


# Bug-5888: registry of in-flight Execute tasks keyed by XMLA SessionId,
# mirroring the JDBC CancelRequest pattern (`jdbc/server.py:_inflight_tasks`,
# Bug-5188). A <Cancel> command carries the same SessionId as the Execute it
# targets (Excel/Power BI reuse one session across requests), so a Cancel on
# that session can look up and cancel the real in-flight query-router call
# instead of returning an unconditional, untruthful empty-success response.
# Only the most recently started task per session is tracked; concurrent
# multi-statement Execute on a single session is not a supported XMLA usage
# pattern for our BI clients, so this is a proportionate simplification.
# Per replica, at most one current task per active session and one cancel
# marker per cancelled live request. Request exit removes both. Cancel must
# reach the owning replica. Restart interrupts requests and clears both.
_xmla_inflight_tasks: dict[str, asyncio.Task] = {}
# Bug-6937 (CF-002-DS-F00201): the previous ``threading.Lock`` was the wrong
# synchronisation primitive — it guards an ``asyncio.Task`` dict mutated only
# by coroutines on the single-threaded event loop. ``threading.Lock`` is
# semantically incorrect here (it serialises OS threads, not coroutine
# scheduling points) and can mask concurrency bugs.  ``asyncio.Lock``
# serialises at the coroutine-scheduling level, matching the execution model.
_xmla_inflight_lock = asyncio.Lock()
# Bug-6025: the registry holds the Execute REQUEST's own task for the whole
# post-translation phase (primary query, subtotal and member re-queries), not
# only the primary query-router call. A task cancelled by a client <Cancel> is
# recorded here so the Execute path can tell it from any other cancellation
# (client disconnect, shutdown), which must keep propagating.
_xmla_client_cancelled: set[asyncio.Task] = set()


def _consume_client_cancel() -> bool:
    """True when the current task was cancelled by a client <Cancel>.

    Clears the record and the task's pending cancellation so the Execute can
    answer with a fault instead of unwinding.
    """
    task = asyncio.current_task()
    if task is None or task not in _xmla_client_cancelled:
        return False
    _xmla_client_cancelled.discard(task)
    task.uncancel()
    return True


def _flat_rollup_attribute_names(
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> set[str]:
    """Return flat fields that need Excel subtotal lattice registration."""
    cube_dimensions = build_cube_dimensions(dimensions_meta, hierarchy_defs)
    return {
        str(dimension.get("name") or "")
        for dimension in cube_dimensions
        if (
            dimension.get("name")
            and (
                is_standalone_attribute(dimension)
                or (
                    dimension.get("source") != "hierarchy"
                    and is_time_group_member(dimension)
                )
            )
        )
    }


def _parse_accept_encoding(accept_encoding: str) -> dict[str, float]:
    """Parse an ``Accept-Encoding`` header into ``{coding: qvalue}`` (RFC 7231 §5.3).

    Bug-6951: previously the picker used a bare ``"gzip" in header`` substring
    test, which ignored quality weights entirely — so a client sending
    ``gzip;q=0`` (an explicit REFUSAL of gzip) was still served gzip because the
    substring ``gzip`` was present. Each coding may carry a ``;q=<weight>``
    (0.0-1.0; absent means 1.0); ``q=0`` means "not acceptable". A ``*`` token
    sets the default weight for codings not otherwise named.
    """
    weights: dict[str, float] = {}
    for part in (accept_encoding or "").split(","):
        token = part.strip().lower()
        if not token:
            continue
        coding, _, params = token.partition(";")
        coding = coding.strip()
        if not coding:
            continue
        q = 1.0
        for param in params.split(";"):
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 1.0
                break
        # Clamp to the RFC range; malformed high/low values fold to bounds.
        weights[coding] = min(1.0, max(0.0, q))
    return weights


def _pick_content_encoding(accept_encoding: str) -> str:
    """Return the response Content-Encoding to use for a client Accept-Encoding.

    Honors gzip and deflate (the two encodings MSOLAP/Power BI advertise),
    respecting the ``Accept-Encoding`` quality weights (Bug-6951): a coding with
    ``q=0`` is refused, and among acceptable codings the higher q wins (gzip
    breaks a tie, matching the historical preference). Returns "" when neither
    gzip nor deflate is acceptable (identity) — including when the client sent
    ``gzip;q=0`` / ``deflate;q=0`` or only ``identity``.
    """
    weights = _parse_accept_encoding(accept_encoding)
    # A wildcard sets the default weight for any coding not explicitly listed.
    star_q = weights.get("*")
    gzip_q = weights.get("gzip", star_q if star_q is not None else 0.0)
    deflate_q = weights.get("deflate", star_q if star_q is not None else 0.0)
    # Prefer gzip on a tie; only pick a coding that is actually acceptable (q>0).
    if gzip_q > 0 and gzip_q >= deflate_q:
        return "gzip"
    if deflate_q > 0:
        return "deflate"
    return ""


@contextmanager
def _internal_soap_response():
    """Keep intermediate Execute and Discover replies as XML for their consumers."""
    token = _accept_encoding.set(None)
    try:
        yield
    finally:
        _accept_encoding.reset(token)


async def _validate_xmla_session(request: Request, jwt_token: str) -> None:
    # Basic auth may already have checked this exact cached token on this request.
    if getattr(request.state, "xmla_validated_token", None) != jwt_token:
        await validate_session_upstream(jwt_token)


async def _get_probe_response(request: Request, tenant_slug: str | None = None) -> Response:
    """Confirm that the credential can open a live session on this endpoint."""
    jwt_token = getattr(request.state, "jwt_token", "") or ""
    try:
        principal = verify_jwt_token(jwt_token)
        if tenant_slug is not None and principal.tenant_id != tenant_slug:
            return Response(
                status_code=403,
                content="This connection belongs to another workspace.",
                media_type="text/plain",
            )
        await _validate_xmla_session(request, jwt_token)
    except SessionValidationUnavailable as exc:
        return Response(
            status_code=503,
            content="Session authority is temporarily unavailable; retry shortly.",
            media_type="text/plain",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except ValueError:
        return Response(
            status_code=401,
            content="Authentication required.",
            media_type="text/plain",
            headers={"WWW-Authenticate": 'Basic realm="Tessallite XMLA"'},
        )
    return Response(status_code=200, media_type="text/plain")


def _tenant_from_jwt(jwt_token: str) -> str:
    """Extract tenant_id from a real JWT. Returns '' on failure."""
    try:
        payload = verify_jwt_token(jwt_token)
        return payload.tenant_id or ""
    except Exception:
        return ""


async def _admit_xmla_session(
    session_id: str, jwt_token: str, principal: TokenPayload, request: Request,
) -> Response | None:
    """Bind a stateful request, after upstream validation, to its account."""
    if not session_id:
        return None
    owner = principal.account_owner
    if owner is None:
        await session_store.drop_token(session_id, jwt_token)
        return _soap_fault("Authentication required. Sign in again.", "Client", status_code=401)
    if not await session_store.put(session_id, jwt_token, principal=owner):
        return _soap_fault(
            "This Excel session belongs to another signed-in user. Open a new connection.",
            "Client", status_code=403,
        )
    if not await _record_windows_delegation(session_id, request):
        return _soap_fault("Authentication required.", "Client", status_code=403)
    return None


async def _record_windows_delegation(session_id: str, request: Request) -> bool:
    """Bind a verified Windows delegation to the authenticated XMLA session."""
    identity = getattr(request.state, "windows_delegated_identity", "")
    return not identity or await session_store.set_state(
        session_id, windows_auth.DELEGATED_IDENTITY_STATE_KEY, identity,
    )


# ---------------------------------------------------------------------------
# Tenant resolver for server endpoint
# ---------------------------------------------------------------------------

async def _resolve_tenant_from_catalog(xml_root: ET.Element, username: str, jwt_token: str) -> Optional[str]:
    """
    Resolve tenant slug from Catalog property in XMLA Properties.
    Used by the server endpoint (/xmla/) to support Excel's connection flow.

    Return the trimmed Catalog property, or None if it is absent or blank.
    """
    properties = _parse_properties(xml_root)
    catalog = properties.get("Catalog", "").strip()

    if not catalog:
        return None

    # Accept the catalog name as-is — no model-service validation needed
    # for the XMLA discovery protocol.  Validation happens later when
    # an actual DAX/MDX query is executed.
    return catalog


# ---------------------------------------------------------------------------
# A client that has gone away
# ---------------------------------------------------------------------------

def _stops_when_client_gone(endpoint):
    """Stop a request's work when its client closes the connection.

    The gateway sets no limit of its own on such a request: the BI tool decides
    how long it waits. When the tool gives up, the work is cancelled here, so
    the connections it holds to the other services are closed and returned.
    Convert unexpected failures into XMLA faults at the same HTTP boundary.
    """
    @functools.wraps(endpoint)
    async def guarded(request: Request, *args, **kwargs):
        try:
            if request.method != "POST":
                return await endpoint(request, *args, **kwargs)
            await request.body()  # read first: afterwards the only message left is the disconnect
            return await run_until_disconnect(request, endpoint(request, *args, **kwargs))
        except Exception as exc:
            return _xmla_request_error(exc)

    return guarded


# ---------------------------------------------------------------------------
# XMLA server endpoint (SSAS-style - Excel)
# ---------------------------------------------------------------------------

@router.api_route("/xmla", methods=["GET", "POST"])
@router.api_route("/xmla/", methods=["GET", "POST"])
@router.api_route("/xmla/msmdpump.dll", methods=["GET", "POST"])
@router.api_route("/msmdpump.dll", methods=["GET", "POST"])
@_stops_when_client_gone
async def xmla_server_endpoint(request: Request) -> Response:
    """
    XMLA-over-HTTP server endpoint (SSAS-style for Excel).
    Excel connects to single server URL, tenant resolved from Catalog property.
    """
    if request.method == "GET":
        # GET probe required by MSOLAP.
        return await _get_probe_response(request)

    # Bug-5436b: record the client's Accept-Encoding for this request so
    # ``_soap_response`` can gzip/deflate the response body.
    _accept_encoding.set(request.headers.get("accept-encoding", ""))

    # Access authenticated user and JWT token set by BasicAuthMiddleware
    username = getattr(request.state, "username", "")
    jwt_token = getattr(request.state, "jwt_token", "")

    # The sign-in middleware has refused a body over the XMLA request limit.
    body_bytes = await request.body()
    xmla_capture.capture("request", body_bytes)

    # Phase F9 of the code-review remediation: do NOT log the raw SOAP body
    # by default — it may contain credentials or query content. Structured
    # debug log records the user, size, and no payload. Set
    # DEBUG_XMLA_RAW=1 in the environment to re-enable raw payload dump.
    if os.environ.get("DEBUG_XMLA_RAW") == "1":
        logger.debug(
            "xmla soap request: user=%r raw=%s",
            username,
            body_bytes[:8000].decode("utf-8", "replace"),
        )
    else:
        logger.debug("xmla soap request: user=%r bytes=%d", username, len(body_bytes))

    # Parse SOAP envelope and extract session info (critical for Excel handshake)
    try:
        root = ET.fromstring(body_bytes)
    except (ET.ParseError, DefusedXmlException) as exc:
        return _soap_fault(f"Malformed SOAP envelope: {exc}", "Client", status_code=400)

    # Session management — Excel requires SessionId echoed in every response
    session_id = _extract_session_action(root)
    method_el = _find_method(root)
    method_name = _local_name(method_el.tag) if method_el is not None else None
    browser_credential = getattr(request.state, "xmla_browser_credential", None)
    if browser_credential:
        # Never exchange a browser cookie for a resumable XMLA session or
        # combine it with a native client's session/delegation state.
        if (
            session_id or _find_text(root, "EffectiveUserName") or method_name != "Execute"
            or not _is_dax_statement(_find_command_statement(method_el))
        ):
            return _soap_fault(
                "Browser XMLA requests require a stateless DAX query.", "Client", status_code=400,
            )
        jwt_token = browser_credential.token

    # Check session cache if no header token. The cache is persisted
    # to disk so sessions survive ``docker restart`` without Excel
    # having to re-authenticate (Bug F2).
    if not jwt_token and session_id:
        cached = await session_store.get(session_id)
        if cached:
            jwt_token = cached

    # Auth gate: reject unauthenticated requests before any tenant
    # resolution to prevent tenant slug leaks in error messages. A session
    # without a sign-in keeps its state for its owner's next sign-in.
    if not jwt_token:
        return _soap_fault("Authentication required.", "Client", status_code=401)

    try:
        principal = verify_jwt_token(jwt_token)
        if browser_credential and not browser_credential.admits_cookie_payload(principal.extra):
            raise ValueError("Invalid browser session cookie")
    except Exception:
        await session_store.drop_token(session_id, jwt_token)
        return _soap_fault("Authentication required.", "Client", status_code=401)

    # Bug-7322 (gateway consumer half): validate that the session has not
    # been revoked (deactivated user, role demotion, stale token_version).
    try:
        await _validate_xmla_session(request, jwt_token)
    except SessionValidationUnavailable as exc:
        return _soap_fault(
            "Session authority is temporarily unavailable; retry shortly.",
            "Server",
            status_code=503,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except ValueError:
        await session_store.drop_token(session_id, jwt_token)
        return _soap_fault("Authentication required.", "Client", status_code=401)

    refusal = await _admit_xmla_session(session_id, jwt_token, principal, request)
    if refusal is not None:
        return refusal

    try:
        scope = _url_query_scope(request)
    except XmlaScopeConflictError as exc:
        return _soap_fault(str(exc), "Client", status_code=400)
    scope_token = xmla_query_scope.set(scope)
    try:
        catalog_name = await _resolve_tenant_from_catalog(root, username, jwt_token)
        jwt_tenant = principal.tenant_id

        request_type = _find_text(root, "RequestType")
        # Normalize endpoint URL — strip msmdpump.dll so responses always point
        # to the clean server endpoint (MSOLAP appends msmdpump.dll to HTTP URLs)
        endpoint_path = re.sub(r'/msmdpump\.dll\b', '/', request.url.path).rstrip('/') + '/'
        endpoint_url = str(request.url.replace(path=endpoint_path))

        logger.debug(
            "xmla request: catalog=%r tenant=%r type=%s method=%s",
            catalog_name,
            jwt_tenant,
            request_type,
            method_name,
        )

        # Handle Execute requests (e.g. empty MSOLAP handshake or DAX queries)
        if method_name == "Execute":
            return await _handle_execute(
                method_el, jwt_tenant, jwt_token, _reply_session_id(root, session_id),
            )

        # Server-level discovery requests (no catalog specified)
        if not catalog_name and scope.get("model_id"):
            mid, pid, persona, dvid = await _resolve_model_id(
                scope["model_id"], jwt_tenant, jwt_token,
            )
            mid, pid, persona, dvid = await _apply_catalog_scope(
                mid, pid, persona, dvid, jwt_tenant, jwt_token,
            )
            try:
                await get_model_field_surface(
                    mid, jwt_token, persona_id=str(persona["id"]) if persona else None,
                    deployed_version_id=dvid,
                )
            except Exception:
                return _metadata_unavailable_fault()
        if not catalog_name:
            if request_type in ("DISCOVER_DATASOURCES", "MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS",
                                "DISCOVER_SCHEMA_ROWSETS"):
                return await _handle_discover_server_level(root, username, jwt_token, endpoint_url, session_id)
            else:
                logger.debug("xmla server-level request: %s (tenant=%r)", request_type, jwt_tenant)
                method_el = _find_method(root)
                if method_el is None:
                    return _soap_fault("Could not locate XMLA method in SOAP body", "Client")
                return await _handle_discover(method_el, jwt_tenant, jwt_token, endpoint_url, session_id)

        # Catalog discovery uses the session already admitted above.
        if method_el is None:
            return _soap_fault("Could not locate XMLA method in SOAP body", "Client")
        return await _dispatch_admitted_xmla_method(
            root, method_el, jwt_tenant, jwt_token, request, session_id,
        )

    except XmlaScopeConflictError as exc:
        return _soap_fault(str(exc), "Client", status_code=400)
    except XmlaMetadataUnavailableError:
        return _metadata_unavailable_fault()
    finally:
        xmla_query_scope.reset(scope_token)
        if session_id and _ends_session(root):
            await session_store.delete(session_id)


async def _handle_discover_server_level(
    xml_root: ET.Element, username: str, jwt_token: str, endpoint_url: str,
    session_id: str = "",
) -> Response:
    """Handle DISCOVER requests that arrive without a URL-path catalog.

    The caller at ``dispatch_xmla`` guarantees ``request_type`` is one of:

    - ``DISCOVER_SCHEMA_ROWSETS`` — enumerate available schemas. Always
      server-level; the SOAP ``<Catalog>`` property is ignored.
    - ``DISCOVER_DATASOURCES`` — list one SSAS-compatible datasource for
      the server. Describes the server itself; catalog is ignored.
    - ``MDSCHEMA_CATALOGS`` / ``DBSCHEMA_CATALOGS`` — list tenant catalogs.
      If the client passed a SOAP ``<Catalog>`` property, we narrow to
      that catalog via ``_handle_discover``; otherwise we return the
      full set via ``_build_catalogs_all_tenants``.

    CR-002 Finding 10: the function used to contain dead branches for
    ``DISCOVER_PROPERTIES`` (never reached given the caller's type
    filter) and for tenant-specific requests without a catalog (never
    reached for the same reason). The body is now a clean enumeration
    of the four legitimate request types with a logged ``_soap_fault``
    fallback if the caller ever violates its contract.
    """
    request_type = _find_text(xml_root, "RequestType")
    properties = _parse_properties(xml_root)
    restrictions = _parse_restrictions(xml_root)
    catalog_value = properties.get("Catalog", "").strip()
    jwt_tenant = _tenant_from_jwt(jwt_token)

    logger.debug(
        "xmla server-level discover: type=%r soap_catalog=%r tenant=%r",
        request_type,
        catalog_value,
        jwt_tenant,
    )

    if request_type == "DISCOVER_SCHEMA_ROWSETS":
        method_el = _find_method(xml_root)
        if method_el is None:
            return _soap_fault("Could not locate XMLA method in SOAP body", "Client")
        return await _handle_discover(
            method_el, jwt_tenant, jwt_token, endpoint_url, session_id
        )

    if request_type == "DISCOVER_DATASOURCES":
        return _build_datasources_server(endpoint_url, session_id)

    if request_type in ("MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"):
        if catalog_value:
            # Client narrowed the catalog list via the SOAP property.
            # F-002-15: the SOAP Catalog is a MODEL/catalog slug, not a tenant
            # slug. Pass the authenticated tenant (from the JWT) in the
            # tenant_slug parameter — _handle_discover reads the catalog itself
            # from the SOAP PropertyList. Passing catalog_value here put a model
            # slug where a tenant slug was expected (harmless only because the
            # downstream lookup keys off the JWT, but it surfaced the wrong
            # tenant in fault messages and would misroute if tenant plumbing
            # were re-enabled).
            method_el = _find_method(xml_root)
            if method_el is None:
                return _soap_fault("Could not locate XMLA method in SOAP body", "Client")
            return await _handle_discover(
                method_el, jwt_tenant, jwt_token, endpoint_url, session_id
            )
        return await _build_catalogs_all_tenants(
            jwt_token, endpoint_url, restrictions, session_id
        )

    # Caller contract violation — the outer dispatch should never
    # route a different request_type to this function.
    logger.warning(
        "xmla server-level discover called with unexpected request_type=%r",
        request_type,
    )
    return _soap_fault(
        f"Unexpected request type {request_type!r} at server-level discover",
        "Server",
    )


def _build_datasources_server(endpoint_url: str, session_id: str = "") -> Response:
    """
    Build DISCOVER_DATASOURCES response as a single SSAS-compatible server.
    Excel expects ONE datasource representing the server.  Catalogs (databases)
    are listed separately via MDSCHEMA_CATALOGS.
    """
    # Strip any trailing tenant slug from the URL so it points to the server root
    parts = urlsplit(endpoint_url)
    server_url = urlunsplit(parts._replace(path=re.sub(r'/xmla/.*$', '/xmla/', parts.path)))

    from src.dax.mdschema import _build_rowset_xml, _rows_datasources

    rows = _rows_datasources(server_url)

    col_defs = [
        {"name": "DataSourceName", "type": "string", "required": True},
        {"name": "DataSourceDescription", "type": "string"},
        {"name": "URL", "type": "string"},
        {"name": "DataSourceInfo", "type": "string"},
        {"name": "ProviderName", "type": "string"},
        {"name": "ProviderType", "type": "string", "required": True, "maxOccurs": "unbounded"},
        {"name": "AuthenticationMode", "type": "string", "required": True},
    ]
    xml_body = _build_rowset_xml(col_defs, rows)
    full_response = (
        f'<tns:DiscoverResponse>\n'
        f'  {xml_body}\n'
        f'</tns:DiscoverResponse>'
    )
    return _soap_response(full_response, session_id=session_id)


async def _build_catalogs_all_tenants(
    jwt_token: str, endpoint_url: str, restrictions: dict,
    session_id: str = "",
) -> Response:
    """
    Build MDSCHEMA_CATALOGS response listing all accessible models as catalogs.

    Excel expects this to list all databases (models) the user can access.
    Uses the tenant_id from the JWT to list models for the authenticated tenant.

    Phase 8 persona-as-catalog: each model is exposed as the business
    base catalog ``<slug>`` plus one sibling catalog per persona named
    ``<slug>_<persona.slug>``. The seeded ``technical`` persona
    reproduces the previous ``_technical`` variant; other personas
    surface as their own catalogs so Excel users can pick the shape
    they need from the connect dialog.
    """
    jwt_tenant = _tenant_from_jwt(jwt_token)
    rows = []
    try:
        models = await list_all_models_for_tenant(jwt_tenant, jwt_token)
        if getattr(models, "failed_projects", ()):
            return _metadata_unavailable_fault()
        for model in await _enrich_catalogue_models(models, jwt_tenant, jwt_token):
            base_slug = model.get("slug") or str(model["id"])
            display = model.get("display_name", "")
            # Bug-9825: the published name is the qualified identity; the
            # readable project and model names move into the caption, which is
            # where a display name belongs. Falls back to the slug only when the
            # ids are unusable, so a malformed identity is never published.
            project_label = model.get("project_slug") or ""
            for persona, group, label_suffix in catalog_views(
                model["personas"], model["fact_group_views"]
            ):
                rows.append({
                    "CATALOG_NAME": build_catalog_name(
                        jwt_tenant, project_label, base_slug,
                        persona["slug"] if persona else "", group["slug"] if group else "",
                    ),
                    "DESCRIPTION": f"{display}{label_suffix}".strip(),
                    "ROLES": "",
                    "DATE_MODIFIED": str(system_snapshot_get("xmla.metadata_modified_at")),
                    "COMPATIBILITY_LEVEL": "1600",
                    "TYPE": "1",
                })
    except Exception as exc:
        logger.warning("Failed to list models for catalogs: %s", exc)
        return _metadata_unavailable_fault()

    col_defs = [
        {"name": "CATALOG_NAME", "type": "string"},
        {"name": "DESCRIPTION", "type": "string"},
        {"name": "ROLES", "type": "string"},
        {"name": "DATE_MODIFIED", "type": "dateTime"},
        {"name": "COMPATIBILITY_LEVEL", "type": "int"},
        {"name": "TYPE", "type": "int"},
    ]
    from src.dax.mdschema import _build_rowset_xml

    xml_body = _build_rowset_xml(col_defs, rows)
    full_response = (
        f'<tns:DiscoverResponse>\n'
        f'  {xml_body}\n'
        f'</tns:DiscoverResponse>'
    )
    return _soap_response(full_response, session_id=session_id)


async def _enrich_catalogue_models(
    models: list[dict[str, Any]], tenant_slug: str, jwt_token: str,
) -> list[dict[str, Any]]:
    """Load each model's personas and governed views with one request client.

    A model's view lookup starts as soon as its personas arrive. Results from
    resolving a restricted catalogue can be reused by the same Discover.
    """
    import asyncio as _aio_catalog

    known_views = _resolved_catalogue_views.get()

    async def load_models() -> list[dict[str, Any]]:
        async with fact_group_view_client() as client:
            async def enrich(model: dict[str, Any]) -> dict[str, Any]:
                mid = str(model.get("id", ""))
                version = str(model.get("deployed_version_id") or "")
                generation = model_cache_generation(model)
                key = (mid, version, *generation)
                if known_views is not None and key in known_views:
                    personas, views = known_views[key]
                else:
                    personas = await get_model_personas(
                        mid, tenant_slug, jwt_token,
                        project_id=str(model.get("project_id", "")),
                        client=client,
                        **({"security_epoch": model["security_epoch"]} if generation else {}),
                    )
                    views = await get_model_fact_group_views(
                        mid, tenant_slug, jwt_token, personas,
                        version, client=client,
                        **({"model_generation": generation} if generation else {}),
                    )
                    if not isinstance(personas, list) or not isinstance(views, dict):
                        raise XmlaMetadataUnavailableError(
                            f"Catalogue views for model {mid} are unavailable."
                        )
                enriched = {
                    **model,
                    "personas": personas,
                    "fact_group_views": views,
                }
                enriched.setdefault("tenant_slug", tenant_slug)
                return enriched

            return await _aio_catalog.gather(*(enrich(model) for model in models))

    # The metadata owners coalesce equal in-flight requests across Discover
    # calls. Keep this request's shared client alive if its caller disconnects
    # while another Discover still awaits one of those owner tasks.
    task = _aio_catalog.create_task(load_models())
    try:
        return await _aio_catalog.shield(task)
    except _aio_catalog.CancelledError:
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        raise


# ---------------------------------------------------------------------------
# XMLA tenant endpoint (Power BI / API style)
# ---------------------------------------------------------------------------

# Mirrors TenantCreate's slug pattern (^[a-z0-9_-]+$). A malformed path
# segment (e.g. "acme-demo," from a copy-paste with a trailing comma) used to
# half-work — cross-tenant auth succeeded and discovery answered — which hid
# the typo from the BI client instead of surfacing it (Bug-5534 diagnosis).
_TENANT_SLUG_RE = re.compile(r"^[a-z0-9_-]+$")


@router.api_route("/xmla/{tenant_slug}", methods=["GET", "POST"])
async def xmla_tenant_endpoint(tenant_slug: str, request: Request) -> Response:
    """XMLA-over-HTTP endpoint with tenant in path (Power BI / API style)."""
    return await _xmla_tenant_request(request, tenant_slug)


@_stops_when_client_gone
async def _xmla_tenant_request(request: Request, tenant_slug: str) -> Response:
    """
    XMLA-over-HTTP endpoint with tenant in path (Power BI / API style).
    Kept for backwards compatibility with Power BI and direct API users.
    """
    if not _TENANT_SLUG_RE.fullmatch(tenant_slug):
        logger.warning(
            "xmla tenant endpoint called with malformed tenant slug %r", tenant_slug
        )
        return Response(
            status_code=404,
            content=(
                f"Unknown workspace path segment {tenant_slug!r}. Use the "
                "workspace slug only, e.g. /api/v1/xmla/acme-demo"
            ),
            media_type="text/plain",
        )

    # Bug-6948 (CF-002-GPT-F00201): handle authenticated GET probes
    # consistently with the server endpoint (/xmla).  MSOLAP and Power BI
    # issue a GET to discover whether the endpoint is live before sending
    # XMLA POST traffic.  The server endpoint returns 200; the tenant
    # endpoint must do the same.
    if request.method == "GET":
        return await _get_probe_response(request, tenant_slug)

    username = getattr(request.state, "username", "")
    jwt_token = getattr(request.state, "jwt_token", "")
    # Bug-5436b: record the client's Accept-Encoding for response compression.
    _accept_encoding.set(request.headers.get("accept-encoding", ""))
    # The sign-in middleware has refused a body over the XMLA request limit.
    body_bytes = await request.body()
    xmla_capture.capture("request", body_bytes)

    logger.debug("xmla tenant resolved: tenant=%r user=%r", tenant_slug, username)
    try:
        scope = _url_query_scope(request)
    except XmlaScopeConflictError as exc:
        return _soap_fault(str(exc), "Client", status_code=400)
    scope_token = xmla_query_scope.set(scope)
    try:
        return await _handle_xmla_request(tenant_slug, username, jwt_token, body_bytes, request)
    except XmlaScopeConflictError as exc:
        return _soap_fault(str(exc), "Client", status_code=400)
    finally:
        xmla_query_scope.reset(scope_token)


# Bug-5534 (remaining Power BI Desktop half): the PBI data-source dialog can
# nest the WHOLE gateway URL after the base path, so the request line becomes
#   POST /api/v1/xmlahttps%3A//sql.cloud.tessallite.io%3A8080/api/v1/xmla
# (verbatim from the live GCP gateway log, 2026-06-25). Note there is no
# separator between ``xmla`` and ``https`` — the appended text is glued to the
# base path — so neither ``/xmla`` nor ``/xmla/{tenant_slug}`` matches it and
# FastAPI answered a bare 404 "Not Found". The user sees a connection failure
# with nothing pointing at the URL they typed, which is why this half of
# Bug-5534 stayed open through several rounds of live diagnosis.
#
# This route recognises the shape and answers with the SAME actionable 404 the
# malformed-slug guard above returns. It deliberately does NOT silently
# dispatch the request to a tenant guessed out of the appended text: the
# recorded Bug-5534 decision (see ``_TENANT_SLUG_RE``) is that a malformed
# XMLA URL must be surfaced, because the earlier half-working behaviour hid
# the typo from the BI client instead of getting it corrected. Recovering here
# would leave a broken connection string in place to fail again elsewhere.
_XMLA_APPENDED_URL_HINT_RE = re.compile(r"https?://", re.IGNORECASE)
# ``scheme://user:password@host`` — a pasted connection URL can carry embedded
# credentials, so the userinfo is stripped before the path is logged OR echoed.
# Greedy up to the LAST ``@`` before the next path separator: a decoded
# userinfo can itself contain an ``@`` (``admin@acme-demo.com:pw@host``), and a
# lazy match would leave the password behind.
#
# The scheme alternation accepts percent-encoded separators (``https%3A//``,
# ``https%3A%2F%2F``) because that is the shape Power BI Desktop actually
# appended in the live Bug-5534 log, and because this pattern is applied to the
# RAW path first — see ``_safe_malformed_path``.
_URL_USERINFO_RE = re.compile(
    r"(https?(?::|%3A)(?:/|%2F){2})[^/\s]*@", re.IGNORECASE,
)
# Last-resort net: everything from the scheme to the LAST ``@`` in the string.
# Only used when the precise pattern above provably left a userinfo behind (see
# ``_residual_userinfo``), because it can also swallow a ``@`` that belongs to
# the path. Losing diagnostic detail is always preferable to echoing a secret.
_URL_ANY_USERINFO_RE = re.compile(r"(https?://).*@", re.IGNORECASE)
_REDACTION = "[REDACTED]@"
# Route segment this catch-all is mounted on, used to recover the raw appended
# tail from the ASGI ``raw_path``.
_XMLA_ROUTE_SEGMENT = "/xmla"
# Cap on how much of a malformed path is repeated back, so a pasted blob does
# not become an unbounded log line or response body.
_MALFORMED_PATH_ECHO_LIMIT = 120


def _residual_userinfo(text: str) -> bool:
    """True when a ``scheme://...@`` userinfo survived redaction unredacted.

    Compares the whole userinfo against the marker rather than testing a
    suffix: a password crafted to END in ``[REDACTED]`` would otherwise pass
    the check and leave the rest of the credential in place. Any ``@`` between
    the scheme and the host that is not exactly the marker is treated as an
    unredacted userinfo — including a benign ``@`` in the path, which is then
    over-redacted. Losing a host name from a 404 message is always cheaper
    than echoing a secret.
    """
    m = _URL_ANY_USERINFO_RE.search(text)
    if not m:
        return False
    return m.group(0)[len(m.group(1)):] != _REDACTION


def _raw_appended_path(request: Request, decoded_fallback: str) -> str:
    """The still percent-encoded appended path, taken off the ASGI scope.

    ``raw_path`` is optional in the ASGI spec, so the decoded path parameter
    remains the fallback; ``_safe_malformed_path`` stays safe on either input.
    """
    raw = request.scope.get("raw_path")
    if not isinstance(raw, (bytes, bytearray)):
        return decoded_fallback
    text = raw.decode("latin-1", "replace")
    idx = text.find(_XMLA_ROUTE_SEGMENT)
    if idx < 0:
        return decoded_fallback
    return text[idx + len(_XMLA_ROUTE_SEGMENT):]


def _safe_malformed_path(raw_path: str) -> str:
    """Redact embedded credentials and cap the length of a path we echo.

    Takes the RAW, still percent-encoded path. sol review F-CR-03: redacting
    after decoding is unsound, because decoding destroys the authority boundary
    the pattern relies on — ``pw%2Ftail@host`` becomes ``pw/tail@host`` and
    ``[^/\\s]*@`` then stops at the decoded ``/`` before it ever reaches the
    ``@``, substituting nothing and echoing the password verbatim. Percent-
    encoded whitespace failed identically. In the encoded form a ``/`` or a
    space inside the userinfo is necessarily escaped, so the first literal
    ``/`` really is the path separator and the match is correct.

    Three passes, each strictly a net under the previous one:
    1. the precise pattern on the raw path (the sound case);
    2. the same pattern after decoding, for a credential only revealed by
       decoding (an escaped scheme with an otherwise clean userinfo) — the
       substitution is idempotent, so this can never un-redact;
    3. the blunt scheme-to-last-``@`` pattern, only if a userinfo demonstrably
       survived — which is possible when ``raw_path`` is unavailable and the
       decoded credential contains a delimiter.
    """
    redacted = _URL_USERINFO_RE.sub(rf"\1{_REDACTION}", raw_path)
    redacted = _URL_USERINFO_RE.sub(rf"\1{_REDACTION}", unquote(redacted))
    if _residual_userinfo(redacted):
        redacted = _URL_ANY_USERINFO_RE.sub(rf"\1{_REDACTION}", redacted)
    if len(redacted) > _MALFORMED_PATH_ECHO_LIMIT:
        redacted = redacted[:_MALFORMED_PATH_ECHO_LIMIT] + "..."
    return redacted


@router.api_route("/xmla{appended_path:path}", methods=["GET", "POST"])
async def xmla_malformed_path_endpoint(appended_path: str, request: Request) -> Response:
    """Explain a malformed XMLA URL instead of returning a bare 404.

    Only reached when no concrete XMLA route matched, because every concrete
    route (``/xmla``, ``/xmla/``, ``/xmla/msmdpump.dll``, ``/xmla/{tenant}``)
    is registered ahead of this one and Starlette matches in registration
    order.
    """
    # The hint check runs on the decoded path (an escaped ``https%3A//`` is
    # still an appended URL); the echoed path is redacted from the RAW path,
    # because decoding first would hide the credential boundary (F-CR-03).
    looks_appended = bool(_XMLA_APPENDED_URL_HINT_RE.search(unquote(appended_path)))
    safe_path = _safe_malformed_path(_raw_appended_path(request, appended_path))
    logger.warning(
        "xmla malformed path: path=%r url_appended=%s", safe_path, looks_appended,
    )
    detail = (
        "A full URL appears to have been appended to the XMLA endpoint. "
        if looks_appended else ""
    )
    return Response(
        status_code=404,
        content=(
            f"Malformed XMLA endpoint path {safe_path!r}. {detail}"
            "Use the server URL on its own — /api/v1/xmla for Excel (pick the "
            "workspace as the catalog), or /api/v1/xmla/<workspace> for Power "
            "BI Desktop, e.g. /api/v1/xmla/acme-demo. Do not paste the whole "
            "address a second time into the server field."
        ),
        media_type="text/plain",
    )


# ---------------------------------------------------------------------------
# Common XMLA request handler
# ---------------------------------------------------------------------------

async def _handle_xmla_request(tenant_slug: str, username: str, jwt_token: str, body_bytes: bytes, request: Request) -> Response:
    """Authenticate and dispatch XMLA requests addressed to a tenant URL."""
    root = None
    session_id = ""
    if body_bytes:
        try:
            root = ET.fromstring(body_bytes)
            session_id = _extract_session_action(root)
        except (ET.ParseError, DefusedXmlException):
            pass

    # Check session cache if no header token. Allows requests
    # without Authorization to succeed as long as a prior request
    # on the same session already authenticated. Persisted via
    # ``session_store`` so it survives ``docker restart`` (Bug F2).
    if not jwt_token and session_id:
        cached = await session_store.get(session_id)
        if cached:
            jwt_token = cached

    logger.debug(
        "xmla auth: tenant=%r user=%r session=%r",
        tenant_slug,
        username,
        session_id,
    )

    if not jwt_token:
        return _soap_fault("Authentication required.", "Client", status_code=401)

    try:
        principal = verify_jwt_token(jwt_token)
    except Exception:
        await session_store.drop_token(session_id, jwt_token)
        return _soap_fault("Authentication required.", "Client", status_code=401)

    if principal.tenant_id != tenant_slug:
        return _soap_fault("This connection belongs to another workspace.", "Client", status_code=403)

    # Bug-7322 (gateway consumer half): validate that the session has not
    # been revoked (deactivated user, role demotion, stale token_version).
    try:
        await _validate_xmla_session(request, jwt_token)
    except SessionValidationUnavailable as exc:
        return _soap_fault(
            "Session authority is temporarily unavailable; retry shortly.",
            "Server",
            status_code=503,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except ValueError:
        await session_store.drop_token(session_id, jwt_token)
        return _soap_fault("Authentication required.", "Client", status_code=401)

    refusal = await _admit_xmla_session(session_id, jwt_token, principal, request)
    if refusal is not None:
        return refusal

    # Ensure we have a valid parsed body to continue
    if root is None:
        try:
            root = ET.fromstring(body_bytes)
        except (ET.ParseError, DefusedXmlException) as exc:
            return _soap_fault(f"Malformed SOAP envelope: {exc}", "Client", status_code=400)

    # An admitted EndSession ends the session even when its body carries no
    # Discover or Execute, as on the server endpoint.
    try:
        method_el = _find_method(root)
        if method_el is None:
            return _soap_fault("Could not locate XMLA method in SOAP body", "Client")
        return await _dispatch_admitted_xmla_method(
            root, method_el, tenant_slug, jwt_token, request, session_id,
        )
    finally:
        if session_id and _ends_session(root):
            await session_store.delete(session_id)


async def _dispatch_admitted_xmla_method(
    root: ET.Element, method_el: ET.Element, tenant_slug: str, jwt_token: str,
    request: Request, session_id: str,
) -> Response:
    """Dispatch a tenant-scoped method using the request's admitted session."""
    local_name = _local_name(method_el.tag)
    logger.debug("xmla method: %s", local_name)

    try:
        if local_name == "Discover":
            return await _handle_discover(method_el, tenant_slug, jwt_token, str(request.url), session_id)
        if local_name == "Execute":
            return await _handle_execute(
                method_el, tenant_slug, jwt_token, _reply_session_id(root, session_id),
            )
    except XmlaScopeConflictError:
        raise
    except Exception as exc:
        return _xmla_request_error(exc)
    return _soap_fault(f"Unsupported XMLA method: {local_name}", "Client")


# ---------------------------------------------------------------------------
# DISCOVER handler
# ---------------------------------------------------------------------------

def _normalize_restrictions(restrictions: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for key, value in restrictions.items():
        out[key.upper()] = value
    return out


def _member_discover_targets_one_field(
    restrictions: dict[str, list[str]],
    dimensions: list[dict[str, Any]],
) -> bool:
    """Return whether a member request targets one field instead of the cube.

    Bug-9887: an unrestricted MDSCHEMA_MEMBERS request used to enumerate every
    leaf value of every attribute hierarchy.  On the demo model that exposed
    79,576 distinct members and produced 71 MB of XML before a user selected a
    field.  High-cardinality classification cannot be the safety boundary
    because imported models may legitimately have no profiler estimates.

    Hierarchy, level, and member restrictions identify a field directly.  A
    DIMENSION_UNIQUE_NAME is targeted only when it maps to exactly one served
    dimension; group nodes such as [Dimensions] and [Time] must not reintroduce
    a whole-cube scan.
    """
    norm = _normalize_restrictions(restrictions)
    if any(
        norm.get(key)
        for key in (
            "HIERARCHY_UNIQUE_NAME",
            "LEVEL_UNIQUE_NAME",
            "MEMBER_UNIQUE_NAME",
        )
    ):
        return True
    dim_filter = (norm.get("DIMENSION_UNIQUE_NAME") or [None])[0]
    if not dim_filter:
        return False
    if field_list_grouping_enabled() and dim_filter in {
        STANDALONE_GROUP_UNIQUE_NAME,
        HIERARCHY_GROUP_UNIQUE_NAME,
        TIME_GROUP_UNIQUE_NAME,
    }:
        return False
    matches = sum(
        1 for dimension in dimensions
        if dimension_unique_name_for(dimension) == dim_filter
    )
    return matches == 1


def _member_page_limit() -> int:
    """Bounded first-page size for a whole-level member enumeration (Bug-6602).

    ``MEMBER_DISCOVERY_LIMIT`` (default 100000, Bug-5436a) is a *completeness*
    cap for filter dropdowns, not a page size: materialising 100k members into
    a synchronous SOAP rowset is tens of MB that Excel parses on its UI thread
    (the freeze in Fable diagnostic §3). For a browse gesture (select/expand a
    dimension) we emit at most a bounded first page instead. Configurable via
    ``XMLA_MEMBER_PAGE_LIMIT`` and never larger than ``MEMBER_DISCOVERY_LIMIT``.
    TREE_OP children / specific-member drills are already parent-bounded and are
    not subject to this page cap.
    """
    discovery_cap = int(_get_settings().MEMBER_DISCOVERY_LIMIT)
    raw = os.environ.get("XMLA_MEMBER_PAGE_LIMIT", "").strip()
    page = 10000
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                page = parsed
        except ValueError:
            pass
    return max(1, min(page, discovery_cap))


def _hier_level_names(dimension: dict[str, Any]) -> list[str]:
    levels = dimension.get("levels") or []
    if not levels:
        return [dimension.get("name", "")]
    if isinstance(levels[0], dict):
        ordered = sorted(levels, key=lambda item: int(item.get("ordinal", 0)))
        return [str(item.get("name", "")).strip() for item in ordered if str(item.get("name", "")).strip()]
    return [str(item).strip() for item in levels if str(item).strip()]


def _member_level_maps(
    dimensions: list[dict[str, Any]], hierarchies: list[dict[str, Any]],
) -> tuple[dict[str, frozenset[str]], dict[str, tuple[str, tuple[str, ...]]]]:
    """The scoped cube's flat qualifiers and ordered hierarchy paths."""
    by_wire = {}
    by_internal = {}
    for dimension in build_cube_dimensions(dimensions, hierarchies):
        levels = _hier_level_names(dimension)
        qualifiers = None
        if len(levels) == 1:
            # Plain Execute axes can report the hierarchy name as the level.
            legacy_level = dimension.get("model_hierarchy_name") or dimension["name"]
            qualifiers = frozenset((levels[0].casefold(), legacy_level.casefold()))
        wire = hierarchy_unique_name_for(dimension)
        metadata = (qualifiers, wire, tuple(levels))
        by_wire[wire.casefold()] = metadata
        by_internal[internal_hierarchy_unique_name_for(dimension).casefold()] = metadata
    # Discover suppresses standalone copies of calendar levels. Saved MDX can
    # still name an admitted level key as a flat field in its internal form.
    for dimension in dimensions:
        if dimension.get("is_time_dim") and (
            dimension.get("is_calculated_attribute") or dimension.get("user_defined_attribute_id")
        ):
            internal = internal_hierarchy_unique_name_for(dimension)
            level = dimension["name"]
            by_internal.setdefault(internal.casefold(), (frozenset({level.casefold()}), internal, (level,)))
    by_name = by_internal | by_wire
    return (
        {name: qualifiers for name, (qualifiers, _, _) in by_name.items() if qualifiers},
        {name: (wire, levels) for name, (_, wire, levels) in by_name.items()},
    )


def _is_dax_statement(statement: str | None) -> bool:
    """Classify a DAX command using the DAX parser's syntax tree."""
    return _dax_classify(_strip_leading_mdx_comments(statement or "")) is not None


def _normalize_wire_mdx(
    text: str,
    dimensions_meta: list[dict[str, Any]] | None = None,
    hierarchy_defs: list[dict[str, Any]] | None = None,
) -> str:
    """Rewrite WIRE grouped hierarchy references to the INTERNAL grammar.

    ``[Dimensions].[account_type]`` -> ``[account_type].[account_type]``

    Bug-9771. Excel addresses a grouped field by the conformant wire name the
    MDSCHEMA rowsets advertise, but every parser, member resolver and axis
    builder in this gateway works in the internal ``[Name].[Name]`` form.

    MODEL-AWARE, not syntactic. The translation is driven by the SAME identity
    map the outbound side uses (``mdx_execute.wire_hierarchy_map``, derived from
    ``cube_model.build_cube_dimensions``), so inbound and outbound can never
    drift apart. An earlier version pattern-matched the literal group names,
    which would happily rewrite a reference to a genuine field NAMED
    ``Dimensions`` or ``Hierarchies``, and would rewrite unknown hierarchies
    that no longer exist in the model. Only names the model actually maps are
    touched; anything else is left exactly as the client sent it.

    Level/member suffixes are preserved because the match is an exact-prefix
    swap: ``[Dimensions].[account_type].[(All)].Members`` becomes
    ``[account_type].[account_type].[(All)].Members``.

    A colliding hierarchy retains its older ungrouped spelling on input.
    Apply this at the wire boundary, before planning the statement.

    DAX (``EVALUATE`` / ``DEFINE``) is returned UNCHANGED: DAX does not use the
    MDX hierarchy grammar, and blindly rewriting matching text inside a DAX
    expression or string literal could alter a RESULT VALUE rather than an
    identity.
    """
    if not text or "[" not in text:
        return text
    if _is_dax_statement(text):
        return text
    from src.dax.cube_model import wire_hierarchy_map

    hier_map = wire_hierarchy_map(dimensions_meta, hierarchy_defs)
    if not hier_map:
        return text
    wire_to_internal = {wire.casefold(): internal for internal, wire in hier_map.items()}
    for hierarchy in hierarchy_defs or []:
        if model_name := hierarchy.get("model_hierarchy_name"):
            wire_to_internal.setdefault(
                _mdx_hierarchy_head(model_name, model_name).casefold(),
                _mdx_hierarchy_head(hierarchy["name"], hierarchy["name"]),
            )
    references = expression_references(text) if text.lstrip().startswith("[") else statement_references(text)
    return rename_hierarchy_heads(text, references, wire_to_internal)


def _member_spans(nodes: Iterable[MdxNode]) -> frozenset[tuple[int, int]]:
    """Where a name standing alone in a set expression is read as a member.

    Only the later arguments of the drill functions take a hierarchy itself.
    """
    found: set[tuple[int, int]] = set()

    def visit(node: MdxNode) -> None:
        if node.kind == "ref":
            found.add((node.start, node.end))
            return
        arguments = node.args()
        if node.kind == "call" and node.name.casefold().startswith(("drill", "toggledrill")):
            arguments = arguments[:1]
        for argument in arguments:
            for item in argument:
                visit(item)

    for node in nodes:
        visit(node)
    return frozenset(found)


def _with_full_hierarchy_names(
    statement: str, named_sets: list[dict[str, Any]], session_members: list[dict[str, Any]],
    cube_dimensions: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """The statement, the saved sets and the session members it uses, with
    every hierarchy written by its unique name.

    The cube name after FROM and a DRILLTHROUGH's RETURN columns are not
    hierarchy references.
    """
    parsed = parse_mdx_statement(statement)
    references = statement_references(statement)
    set_names = frozenset(
        reference.node.segments[0].text.casefold() for reference in references
        if reference.declared and len(reference.node.segments) == 1
    ) | {str(named_set.get("name") or "").casefold() for named_set in named_sets}
    query_end = max(parsed.from_clause_span[1], parsed.where_span[1]) if parsed.is_drillthrough else len(statement)
    cube = parsed
    while cube.subselect is not None:
        cube = cube.subselect
    from_start, from_end = cube.from_clause_span

    def qualified(text: str, references, nodes: Iterable[MdxNode] = ()) -> str:
        return qualify_hierarchy_names(
            text, references, cube_dimensions, set_names, _member_spans(nodes),
        )

    def expression(text: str) -> str:
        return qualified(text, expression_references(text))

    def set_expression(text: str | None) -> str | None:
        return qualified(text, expression_references(text), parse_mdx_expression(text).nodes) if text else text

    set_nodes = list(statement_axis_nodes(statement) or ())
    if parsed.with_sets:
        set_nodes += [
            node for node in statement_expression_nodes(statement) or ()
            if any(start <= node.start < end for start, end in (declared.span for declared in parsed.with_sets))
        ]
    return (
        qualified(statement, [
            reference for reference in references
            if reference.node.start < query_end and not from_start <= reference.node.start < from_end
        ], set_nodes),
        [{**named_set, "expression": set_expression(named_set.get("expression"))} for named_set in named_sets],
        [
            {**member, "name": expression(member["name"]), "definition": expression(member["definition"])}
            for member in session_members
        ],
    )


def _single_name_references(
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
    dim_names: list[str] | None,
) -> set[str]:
    """What one bracketed name on an axis may be besides a set (case-folded):
    ``[Measures]``, a dimension or a hierarchy of the model, in the wire or the
    internal spelling."""
    from src.dax.cube_model import wire_hierarchy_map
    from src.dax.member_uname import first_bracket_body

    names = {"measures"}
    names.update(str(n).casefold() for n in dim_names or [])
    names.update(
        str(h.get("name", "")).casefold() for h in hierarchy_defs or []
    )
    for internal, wire in wire_hierarchy_map(dimensions_meta, hierarchy_defs).items():
        for unique_name in (internal, wire):
            names.add((first_bracket_body(unique_name) or "").casefold())
    return names


def _build_discover_dimensions(
    raw_dimensions: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Map model metadata to the ordered XMLA cube-dimension list (Bug-6603).

    Delegates to ``cube_model.build_cube_dimensions`` — the single source of the
    cube shape — which (unlike the previous inline merge) preserves each
    hierarchy's id / caption / time typing and marks flat dimensions as
    attribute hierarchies. Every ``mdschema._rows_*`` builder and the member
    discovery path consume this one list, so DISCOVER emits a consistent
    dimension -> hierarchy -> level graph.
    """
    return build_cube_dimensions(raw_dimensions, hierarchy_defs)


def _catalogue_metadata_from_field_surface(
    measures: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    hierarchies: list[dict[str, Any]],
    surface: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    measures = _measures_from_field_surface(measures, surface)
    dimensions = dimensions_from_field_surface(dimensions, surface)
    _apply_glossary_descriptions(measures, dimensions, surface)
    return measures, dimensions, [row for row in hierarchies if str(row.get("id")) in surface["hierarchies"]]


def _level_index_from_unique_name(level_unique_name: str | None, dimension: dict[str, Any]) -> int | None:
    if not level_unique_name:
        return None
    level_names = _hier_level_names(dimension)
    hierarchy, _, _, _ = parse_member_uname(level_unique_name)
    if hierarchy not in {
        hierarchy_unique_name_for(dimension), internal_hierarchy_unique_name_for(dimension),
    }:
        return None
    if level_unique_name == f"{hierarchy}.[(All)]":
        return -1
    for index, level in enumerate(level_names):
        if level_unique_name == f"{hierarchy}.[{level.replace(']', ']]')}]":
            return index
    return None


def _to_preview_member_row(member: dict[str, Any], ordinal: int) -> dict[str, Any]:
    # Bug-3617 (Phase 0.5a/c): carry the member KEY and CAPTION separately so
    # the XMLA member-identity layer can emit MEMBER_KEY/MEMBER_UNIQUE_NAME from
    # the key and MEMBER_CAPTION from the caption. ``name`` stays = key_value for
    # back-compat with the current caption-form emit/match (migrated in Phase 2);
    # ``key_path`` (when the preview supplies it) carries the ancestor key path
    # for parent-less whole-level enumeration (Phase 0.5b).
    if member.get("value_present") or ("value" in member and "key_value" not in member):
        key_value = member.get("value")
    else:
        key_value = member.get("key_value", member.get("key", ""))
    caption = member.get("caption")
    raw_path = member.get("value_path")
    if raw_path is None:
        raw_path = member.get("key_path")
    parent_value = member.get("parent_value") if member.get("parent_value_present") else member.get("parent_key")
    if isinstance(raw_path, list) and len(raw_path) > 1:
        parent_value = raw_path[-2]
    return {
        "name": "" if key_value is None else str(key_value),
        "ordinal": member["member_ordinal"] if member.get("member_ordinal") is not None else ordinal,
        "parent": parent_value,
        "level": str(member.get("level_name") or ""),
        "key": key_value,
        "caption": effective_member_caption(caption, key_value),
        "key_path": list(raw_path) if isinstance(raw_path, list) else None,
        # Preserve model-service's exact decimal reconstruction contract across
        # the preview adapter; downstream MDSCHEMA_MEMBERS restores typed keys.
        "value_type": member.get("value_type"),
        "value_path_types": list(member.get("value_path_types") or []),
        **({"value": member.get("value"), "value_present": True}
           if member.get("value_present") or ("value" in member and "key_value" not in member)
           else {}),
    }


def _member_level_index(
    member_filter: str | None,
    level_filter: str | None,
    dimension: dict[str, Any],
    level_names: list[str],
    level_count: int,
) -> int:
    """Level index of a requested member (Bug-9870).

    Excel's MDSCHEMA_MEMBERS drill requests (TREE_OP self / children /
    siblings) carry the member unique name and TREE_OP only, never
    LEVEL_UNIQUE_NAME. The level is named inside the unique name
    (``[H].[H].[City].&[GB]&[London]``); failing that, the key-path depth
    gives it; a flat caption-form member is level 0.
    """
    _, level_name, _, key_path = parse_member_uname(member_filter)
    lower = [n.lower() for n in level_names]
    if level_name and level_name.lower() in lower:
        return lower.index(level_name.lower())
    if key_path and len(key_path) > 1:
        return min(len(key_path) - 1, max(level_count - 1, 0))
    # Bug-11134: LEVEL_UNIQUE_NAME restricts output members; a canonical
    # input member already identifies its own level for TREE_OP traversal.
    idx = _level_index_from_unique_name(level_filter, dimension)
    if idx is not None and idx >= 0:
        return idx
    return 0


async def _load_hierarchy_descendants(
    *, model_id, project_id, dimension, tenant_slug, jwt_token, restrictions,
    persona_id, level_names, origin_level, origin_path, hierarchy, tree_op,
):
    """Read each level below the origin, retaining full typed coordinates.

    Several parents share one whole-level read (Bug-19448). When that read cannot
    give every full coordinate, for example because the level exceeds the
    discovery limit outside the origin, the children are read parent by parent.
    """
    from src.dax.mdschema import _resolve_member_key_path
    from src.dax.member_uname import (
        canonical_member_uname, member_key_identity, member_key_path_identity,
        member_key_paths_equal, synthetic_all_member_uname,
    )

    if origin_level >= 0 and len(origin_path) != origin_level + 1:
        raise XmlaMetadataUnavailableError("Descendants require a complete ancestor key path.")
    limit = _get_settings().MEMBER_DISCOVERY_LIMIT
    query_budget = _subtotal_grain_budget()
    by_level: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple] = set()
    queries = 0

    def add(level, path, row):
        identity = (level, tuple(member_key_identity(key) for key in path))
        if identity in seen:
            return False
        if len(seen) >= limit:
            raise XmlaMetadataUnavailableError("Descendants exceed the member discovery limit.")
        seen.add(identity)
        by_level.setdefault(str(level), []).append(row)
        return True

    async def load(**level_or_member):
        nonlocal queries
        if queries >= query_budget:
            raise XmlaMetadataUnavailableError("Descendants exceed the XMLA query budget.")
        child_restrictions = {
            key: value for key, value in restrictions.items()
            if key not in {"LEVEL_UNIQUE_NAME", "MEMBER_UNIQUE_NAME", "TREE_OP"}
        }
        child_restrictions.update(level_or_member)
        queries += 1
        return await _load_hierarchy_member_data(
            model_id=model_id, project_id=project_id, dimension=dimension,
            tenant_slug=tenant_slug, jwt_token=jwt_token,
            restrictions=child_restrictions, persona_id=persona_id, _require_complete=True,
            _member_path_verified=True,
        )

    def merge(data, level, parent_path, reference):
        added = []
        for index, rows in data["members_by_level"].items():
            if rows and int(index) != level:
                raise XmlaMetadataUnavailableError("The hierarchy level changed during discovery.")
            for row in rows:
                path = _resolve_member_key_path(
                    row, str(row.get("name", "")), str(row.get("parent") or ""),
                    level, {level: rows}, reference,
                )
                if len(path) != level + 1 or not member_key_paths_equal(path[:-1], parent_path):
                    raise XmlaMetadataUnavailableError("The hierarchy preview returned an incomplete parent path.")
                if add(level, path, row):
                    added.append(path)
        return added

    async def whole_level(level, parents):
        """Every child of *parents* as (path, row), or None without full coordinates."""
        name = level_names[level].replace("]", "]]")
        try:
            data = await load(LEVEL_UNIQUE_NAME=[f"{hierarchy}.[{name}]"])
        except XmlaMetadataUnavailableError:
            return None
        children = {member_key_path_identity(parent): [] for parent in parents}
        for index, rows in data["members_by_level"].items():
            for row in rows:
                if int(index) != level or len(row.get("key_path") or []) != level + 1:
                    return None
                path = _resolve_member_key_path(row, str(row.get("name", "")), "", level, {}, None)
                siblings = children.get(member_key_path_identity(path[:-1]))
                if siblings is not None:
                    siblings.append((path, row))
                elif member_key_paths_equal(path[:len(origin_path)], origin_path):
                    return None
        return [child for siblings in children.values() for child in siblings]

    parents = [origin_path]
    for child_level in range(origin_level + 1, len(level_names)):
        found = await whole_level(child_level, parents) if len(parents) > 1 else None
        if found is not None:
            parents = [path for path, row in found if add(child_level, path, row)]
            continue
        children = []
        for parent_path in parents:
            parent = (
                synthetic_all_member_uname(hierarchy) if child_level == 0
                else canonical_member_uname(
                    hierarchy, level_names[child_level - 1], parent_path,
                    is_multi_level=len(level_names) > 1,
                )
            )
            data = await load(MEMBER_UNIQUE_NAME=[parent], TREE_OP=["1"])
            children.extend(merge(data, child_level, parent_path, parent))
        parents = children

    if tree_op & 4 and origin_level >= 0:
        reference = restrictions["MEMBER_UNIQUE_NAME"][0]
        data = await load(MEMBER_UNIQUE_NAME=[reference], TREE_OP=["4"])
        merge(data, origin_level, origin_path[:-1], reference)

    return {"members": by_level.get("0", []), "levels": level_names, "members_by_level": by_level}


async def _load_hierarchy_member_data(
    *,
    model_id: str,
    project_id: str,
    dimension: dict[str, Any],
    tenant_slug: str,
    jwt_token: str,
    restrictions: dict[str, list[str]],
    persona_id: str | None = None,
    _require_complete: bool = False,
    _member_path_verified: bool = False,
    _verify_preview: bool = False,
    _exact_path: list[Any] | None = None,
) -> dict[str, Any]:
    hierarchy_id = str(dimension.get("hierarchy_id") or "")
    level_names = _hier_level_names(dimension)
    if not hierarchy_id or not level_names:
        return {"members": [], "levels": level_names, "members_by_level": {}}

    norm = _normalize_restrictions(restrictions)
    level_count = len(level_names)
    member_filter = (norm.get("MEMBER_UNIQUE_NAME") or [None])[0]
    level_filter = (norm.get("LEVEL_UNIQUE_NAME") or [None])[0]
    tree_op_raw = (norm.get("TREE_OP") or [None])[0]
    tree_op = int(tree_op_raw) if tree_op_raw and str(tree_op_raw).isdigit() else 0
    _member_hier, member_level, member_grammar, _member_keys = parse_member_uname(
        member_filter,
    )
    member_present = bool(_member_keys) or member_grammar == "all"
    # A real flat source key named ``All`` is emitted as ``.&[All]`` by the
    # canonical member producer (Bug-9789).  It must take the ordinary member
    # path below; only the synthetic bare ``.[All]``/``.[(All)]`` member gets
    # the All short-circuit. The parser also recognizes lowercase spellings.
    parsed_member_is_all = member_grammar == "all"

    if not _member_path_verified and member_grammar in {"key", "caption"}:
        from src.dax.mdschema import _resolve_member_key_path

        legacy_caption = member_grammar == "caption"
        target_level = 0 if legacy_caption else _member_level_index(
            member_filter, level_filter, dimension, level_names, level_count,
        )
        if member_level is not None and member_level.casefold() != level_names[target_level].casefold():
            return {"members": [], "levels": level_names, "members_by_level": {},
                    "resolved_filter_key_path": []}
        if len(_member_keys) != target_level + 1:
            raise XmlaMetadataUnavailableError("Hierarchy members require a complete ancestor key path.")
        resolved = list(_member_keys)

        async def sibling_rows(
            offset: int, *, typed: bool = False, exact_path: list[Any] | None = None,
        ) -> list[dict[str, Any]]:
            parent = (
                canonical_member_uname(
                    _member_hier, level_names[offset - 1], resolved[:offset],
                    is_multi_level=level_count > 1,
                ) if offset else synthetic_all_member_uname(_member_hier)
            )
            siblings = await _load_hierarchy_member_data(
                model_id=model_id, project_id=project_id, dimension=dimension,
                tenant_slug=tenant_slug, jwt_token=jwt_token, persona_id=persona_id,
                restrictions={"MEMBER_UNIQUE_NAME": [parent], "TREE_OP": ["1"]},
                _require_complete=not typed, _member_path_verified=True,
                _verify_preview=typed, _exact_path=exact_path,
            )
            by_level = siblings["members_by_level"]
            if any(int(index) != offset for index, rows in by_level.items() if rows):
                raise XmlaMetadataUnavailableError("The hierarchy level changed during discovery.")
            return by_level.get(str(offset), [])

        def row_path(row: dict[str, Any], offset: int) -> list[Any]:
            return _resolve_member_key_path(
                row, str(row.get("name", "")), str(row.get("parent") or ""),
                offset, {}, None,
            )

        verified_rows = []
        try:
            if legacy_caption:
                resolved, origin_row = resolve_discover_member_caption(
                    _member_keys[0], await sibling_rows(0), flat=level_count == 1,
                )
                verified_rows.append(origin_row)
            else:
                for offset, typed in enumerate(member_uname_typed_key_mask(member_filter)):
                    prefix = resolved[:offset]
                    rows = await sibling_rows(offset, typed=typed)
                    if offset:
                        verified_rows[-1] = {**verified_rows[-1], "children_cardinality": len(rows)}
                    domain = {}
                    for row in rows:
                        path = row_path(row, offset)
                        if len(path) != offset + 1 or not member_key_paths_equal(path[:-1], prefix):
                            raise XmlaMetadataUnavailableError("The hierarchy preview returned an incomplete parent path.")
                        domain[member_key_path_identity(path[-1:])] = (path[-1], row)
                    identity = member_key_path_identity(resolved[offset:offset + 1])
                    lookup_limit = _get_settings().MEMBER_DISCOVERY_LIMIT if offset else _member_page_limit()
                    if typed and identity not in domain and len(rows) >= lookup_limit:
                        # A capped preview cannot disprove an exact key. Query
                        # the coordinate through the same persona-bound preview.
                        requested = resolved[:offset + 1]
                        exact_rows = await sibling_rows(offset, typed=True, exact_path=requested)
                        if len(exact_rows) > 1:
                            raise XmlaMetadataUnavailableError("The member coordinate returned multiple metadata rows.")
                        if not exact_rows or not member_key_paths_equal(row_path(exact_rows[0], offset), requested):
                            raise UnresolvedMemberKeyPath("A member key could not be resolved.")
                        verified_rows.append(exact_rows[0])
                        continue
                    if not typed:
                        legacy = LegacyMemberIndex()
                        for candidate, (key, _) in domain.items():
                            legacy.add(candidate, key, None)
                        identity = legacy.resolve_key(resolved[offset])
                    if identity not in domain:
                        raise UnresolvedMemberKeyPath("A member key could not be resolved.")
                    resolved[offset], origin_row = domain[identity]
                    verified_rows.append(origin_row)
        except UnresolvedMemberKeyPath:
            return {"members": [], "levels": level_names, "members_by_level": {},
                    "resolved_filter_key_path": []}
        reference = canonical_member_uname(
            _member_hier, level_names[target_level], resolved, is_multi_level=level_count > 1,
        )
        data = await _load_hierarchy_member_data(
            model_id=model_id, project_id=project_id, dimension=dimension,
            tenant_slug=tenant_slug, jwt_token=jwt_token, persona_id=persona_id,
            restrictions={**norm, "MEMBER_UNIQUE_NAME": [reference]},
            _require_complete=_require_complete, _member_path_verified=True,
        )
        # Keep the governed metadata and make the origin available when
        # MEMBER_NAME also restricts a request for its relatives.
        by_level = data["members_by_level"]
        if tree_op & 4 and tree_op & (1 | 8) and not tree_op & 16 and target_level < level_count - 1:
            siblings = await _load_hierarchy_member_data(
                model_id=model_id, project_id=project_id, dimension=dimension,
                tenant_slug=tenant_slug, jwt_token=jwt_token, persona_id=persona_id,
                restrictions={**norm, "MEMBER_UNIQUE_NAME": [reference], "TREE_OP": ["4"]},
                _member_path_verified=True,
            )
            by_level.update(siblings["members_by_level"])
        first = 0 if tree_op & 32 else max(0, target_level - bool(tree_op & 2))
        for offset in range(first, target_level + 1):
            rows = by_level.setdefault(str(offset), [])
            path = resolved[:offset + 1]
            for index, row in enumerate(rows):
                if member_key_paths_equal(row_path(row, offset), path):
                    rows[index] = verified_rows[offset]
                    break
            else:
                rows.append(verified_rows[offset])
        if tree_op & 16:
            population = sum(map(len, by_level.values())) - (not tree_op & (4 | 8))
            if population > _get_settings().MEMBER_DISCOVERY_LIMIT:
                raise XmlaMetadataUnavailableError("Descendants exceed the member discovery limit.")
        data["members"] = by_level.get("0", [])
        return {**data, "resolved_filter_key_path": resolved}

    members_by_level: dict[str, list[dict[str, Any]]] = {}
    if tree_op & 16 and member_present:
        return await _load_hierarchy_descendants(
            model_id=model_id, project_id=project_id, dimension=dimension,
            tenant_slug=tenant_slug, jwt_token=jwt_token, restrictions=norm,
            persona_id=persona_id, level_names=level_names,
            origin_level=(-1 if parsed_member_is_all else _member_level_index(
                member_filter, level_filter, dimension, level_names, level_count,
            )),
            origin_path=_member_keys, hierarchy=_member_hier, tree_op=tree_op,
        )

    empty = {"members": [], "levels": level_names, "members_by_level": members_by_level}
    expand_level = 0
    parent_key: Any = None
    parent_key_present = False
    ancestor_keys: list[Any] = []
    if member_present and not parsed_member_is_all:
        current_level = _member_level_index(member_filter, level_filter, dimension, level_names, level_count)
        # Self needs the same child count as a child drill so Excel knows
        # whether to expand it. A leaf needs neither preview.
        needs_children = current_level < level_count - 1 and (not tree_op or tree_op & (1 | 8))
        if needs_children:
            expand_level = current_level + 1
            parent_key = _member_keys[-1]
            parent_key_present = True
            ancestor_keys = _member_keys[:-1]
        elif tree_op & 4:
            expand_level = current_level
            if len(_member_keys) >= 2:
                parent_key = _member_keys[-2]
                parent_key_present = True
                ancestor_keys = _member_keys[:-2]
        else:
            # The resolver already has the requested regular member rows.
            return empty
    elif parsed_member_is_all and tree_op and not tree_op & 1:
        return empty
    elif level_filter:
        idx = _level_index_from_unique_name(level_filter, dimension)
        if idx is not None and idx >= 0:
            expand_level = idx

    # Bug-6602: a whole-level enumeration (no parent_key -> a browse of the
    # entire level, the case that streams a multi-MB payload) is bounded to a
    # first page; TREE_OP drills (parent_key set) are already parent-bounded and
    # keep the full completeness cap so no child is lost.
    if not parent_key_present and not _require_complete:
        sample_size = _member_page_limit()
    else:
        sample_size = _get_settings().MEMBER_DISCOVERY_LIMIT
    try:
        preview = await get_hierarchy_preview(
            model_id=model_id,
            hierarchy_id=hierarchy_id,
            tenant_slug=tenant_slug,
            jwt_token=jwt_token,
            project_id=project_id,
            # Bug-5436a: discovery member cap is configurable (was a silent 1000);
            # truncation is logged below so large hierarchies never lose members
            # without a trace.
            sample_size=sample_size,
            expand_level=expand_level,
            parent_key=parent_key if _exact_path is None else None,
            **({"parent_key_present": True}
               if _exact_path is None and parent_key_present and parent_key is None else {}),
            ancestor_keys=(ancestor_keys or None) if _exact_path is None else None,
            **({"member_path": _exact_path} if _exact_path is not None else {}),
            persona_id=persona_id,
            # Bug-3617 (Phase 0.5b): ask for ancestor key paths; the model-service
            # only returns them for the parent-less single-table enumeration case
            # (target_level>0, no parent_key), so this is a no-op on the root and
            # drill paths and safe to pass unconditionally.
            include_key_path=True,
            # Bug-9895: this path reads ``members`` only. The per-level distinct
            # counts are routed queries now, so asking for them here would spend
            # one query per level on a value nothing below consumes.
            include_level_counts=False,
        )
    except Exception as exc:
        logger.warning(
            "Failed to fetch hierarchy preview for model=%s hierarchy=%s: %s",
            model_id,
            hierarchy_id,
            exc,
        )
        raise XmlaMetadataUnavailableError(
            "Required hierarchy members are temporarily unavailable."
        ) from exc

    preview_members = preview.get("members") or []
    if _exact_path is not None and any(
        member.get("level_name") != level_names[expand_level]
        or member.get("member_ordinal") is None
        or len(member.get("value_path") or []) != len(_exact_path)
        for member in preview_members
    ):
        raise XmlaMetadataUnavailableError("The member coordinate metadata is incomplete.")
    if (_require_complete and len(preview_members) >= sample_size) or (
        (_require_complete or _verify_preview) and any(warning.get("type") in {
            "preview_query_failed", "ancestor_keys_mismatch",
            "ancestor_bound_unsupported", "invalid_level_attribute",
        } for warning in preview.get("warnings") or [])
    ):
        raise XmlaMetadataUnavailableError("A complete hierarchy member preview is unavailable.")
    # Bug-5436a: never truncate member discovery silently — warn if the result
    # filled the cap (the client's filter dropdown is then incomplete).
    # Bug-6602: the effective cap is the ``sample_size`` actually requested
    # (the bounded page for a whole-level browse, the full completeness cap for
    # a drill), so the warning reports the true truncation point.
    _limit = sample_size
    if len(preview_members) >= _limit:
        logger.warning(
            "Member discovery hit the cap (%d) for model=%s hierarchy=%s level=%s — "
            "result may be truncated; raise XMLA_MEMBER_PAGE_LIMIT / "
            "MEMBER_DISCOVERY_LIMIT if this dimension is legitimately larger.",
            _limit, model_id, hierarchy_id, expand_level,
        )
    preview_rows = [
        _to_preview_member_row(member, idx)
        for idx, member in enumerate(preview_members)
    ]
    if parent_key_present and _exact_path is None:
        for row in preview_rows:
            if row.get("key_path") is None:
                row["key_path"] = [*ancestor_keys, parent_key, row["key"]]
            row["parent"] = parent_key
    # F-2: the model-service preview REMOVES levels whose key attribute is
    # excluded by the persona and indexes the served level into that FILTERED
    # list, so the level it actually returns can differ from ``expand_level``
    # (computed here against this hierarchy's UNFILTERED level list — the two
    # sides diverge for a privileged caller whose auto-resolved persona differs
    # from the catalog persona, e.g. an admin browsing a persona-variant
    # catalog). Label the returned members by the level the PREVIEW reports
    # (matched by level name against this hierarchy's levels) so Month members
    # are never filed under the Quarter level. Falls back to ``expand_level``
    # when the preview reports no recognised level name, so the common,
    # non-skewed path is unchanged (there the served level == ``expand_level``).
    served_level = expand_level
    if preview_rows:
        _level_index = {str(n): i for i, n in enumerate(level_names)}
        served_name = str(preview_rows[0].get("level") or "")
        mapped = _level_index.get(served_name)
        if mapped is not None:
            served_level = mapped
    members_by_level[str(served_level)] = preview_rows
    root_members = members_by_level.get("0", [])
    return {
        "members": root_members,
        "levels": level_names,
        "members_by_level": members_by_level,
    }


def _discover_member_cache_key(
    *,
    model_id: str,
    freshness_key: str,
    persona_id: str | None,
    principal_key: str,
    dimension: dict[str, Any],
    member_filter: str | None,
    level_filter: str | None,
    tree_op: str | None,
    flat_fetch_limit: int | None,
) -> str:
    """The member-cache key for one dimension's Discover member fetch.

    Bug-6602: scoped by persona AND per-caller principal. Hierarchies vary by
    member/level/tree-op; flat dimensions enumerate the whole level and vary
    only by the fetch bound (Bug-9865). One builder for the loader and the
    cache-only cardinality reader (Bug-9784), so both read the same entries.
    """
    is_hier = dimension.get("source") == "hierarchy"
    if is_hier:
        restriction_shape = f"{member_filter or ''}|{level_filter or ''}|{tree_op or ''}"
    else:
        restriction_shape = f"limit={flat_fetch_limit or ''}"
    return member_cache.member_key(
        model_id=model_id,
        freshness_key=freshness_key,
        persona_id=persona_id,
        principal_key=principal_key,
        dimension_name=dimension.get("session_source_name") or dimension.get("name", ""),
        source_type="hierarchy" if is_hier else "flat",
        restriction_shape=restriction_shape,
        working_scope_key=query_scope_cache_identity(),
    )


def _cached_browse_member_data(
    *,
    model_id: str,
    freshness_key: str,
    persona_id: str | None,
    jwt_token: str,
    dimensions: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Bug-9784: member data ALREADY in the member cache from an unrestricted
    browse, for MDSCHEMA_HIERARCHIES / MDSCHEMA_LEVELS cardinality estimates.

    Never fetches: the cardinality columns are estimates, and a catalogue
    request must not fan out to the source. A dimension with no cached browse
    keeps the builder's default.
    """
    if not freshness_key:
        return {}
    principal_key = member_cache.principal_fingerprint(jwt_token)
    flat_limit = _member_page_limit() + 1
    out: dict[str, dict[str, Any]] = {}
    for d in dimensions:
        dname = d.get("name", "")
        if not dname:
            continue
        cached = member_cache.get_member_data(_discover_member_cache_key(
            model_id=model_id, persona_id=persona_id, freshness_key=freshness_key,
            principal_key=principal_key, dimension=d,
            member_filter=None, level_filter=None, tree_op=None,
            flat_fetch_limit=flat_limit,
        ))
        if isinstance(cached, dict):
            # Counts only: never let cached data change the advertised level
            # STRUCTURE (the builders fall back to dim_data["levels"]).
            out[hierarchy_unique_name_for(d)] = {
                k: v for k, v in cached.items()
                if k in ("members", "members_by_level")
            }
    return out


async def _load_discover_member_data(
    *,
    model_id: str,
    project_id: str,
    dimensions: list[dict[str, Any]],
    tenant_slug: str,
    jwt_token: str,
    restrictions: dict[str, list[str]],
    persona_id: str | None = None,
    freshness_key: str = "",
) -> dict[str, dict[str, Any]]:
    """Load member data for MDSCHEMA_MEMBERS discovery.

    Bug-5189: ``persona_id`` is threaded through to
    ``get_dimension_members`` so the query-router enforces persona-level
    dimension allow-lists and row-level security. Without this a
    restricted persona could enumerate all members of a dimension it
    should not see.
    """
    import asyncio

    norm = _normalize_restrictions(restrictions)
    dim_filter = (norm.get("DIMENSION_UNIQUE_NAME") or [None])[0]
    hier_filter = (norm.get("HIERARCHY_UNIQUE_NAME") or [None])[0]
    member_filter = (norm.get("MEMBER_UNIQUE_NAME") or [None])[0]
    level_filter = (norm.get("LEVEL_UNIQUE_NAME") or [None])[0]
    tree_op = (norm.get("TREE_OP") or [None])[0]

    # Narrow by the advertised XMLA identity before consulting the legacy
    # ungrouped spelling. The bare model name can name two different grains.
    member_hierarchy, _, _, _ = parse_member_uname(member_filter or level_filter)
    requested_hierarchy = hier_filter or member_hierarchy
    dims_to_fetch = [
        dimension for dimension in dimensions
        if not dim_filter or dimension_unique_name_for(dimension) == dim_filter
    ]
    if dim_filter and not dims_to_fetch:
        # Older requests named the ungrouped dimension even when its current
        # wire identity belongs to a group.
        ungrouped_name = first_bracket_body(dim_filter)
        legacy_dimensions = [d for d in dimensions if d.get("name") == ungrouped_name]
        if len(legacy_dimensions) == 1:
            dims_to_fetch = legacy_dimensions
    if requested_hierarchy:
        exact = [
            dimension for dimension in dims_to_fetch
            if hierarchy_unique_name_for(dimension) == requested_hierarchy
        ]
        legacy = [
            dimension for dimension in dims_to_fetch
            if internal_hierarchy_unique_name_for(dimension) == requested_hierarchy
        ]
        dims_to_fetch = exact or (legacy if len(legacy) == 1 else [])
    elif member_filter or level_filter:
        dims_to_fetch = []

    page_limit = _member_page_limit()
    # Bug-6602: the per-caller fingerprint scopes the member cache to the
    # security context that actually filters the members. Member discovery
    # compiles ROW-LEVEL SECURITY from the caller's Principal (not the persona),
    # so users sharing a persona (incl. every business-base user) get different
    # filtered lists; keying on persona alone would leak one user's rows to
    # another. The persona still keys allow-list/persona scoping separately.
    principal_key = member_cache.principal_fingerprint(jwt_token)

    # Bug-6602: distinguish a specific-member lookup (Excel validating/resolving
    # one selected member) from a whole-level browse. Only a browse can stream a
    # multi-MB payload and is subject to the first-page cap; a specific-member
    # request must NOT be capped, or a flat member beyond the page boundary would
    # silently vanish from the pivot. (Flat dims have no parent pushdown, so the
    # whole level is fetched and re-filtered downstream to the one member.)
    _, _, member_grammar, _ = parse_member_uname(member_filter)
    is_specific_member = member_grammar in ("key", "caption")
    apply_flat_cap = not is_specific_member
    resolve_legacy_member = member_grammar == "caption" or (
        member_grammar == "key" and not all(member_uname_typed_key_mask(member_filter))
    )

    # Bug-9865: when the browse cap applies, bound the SOURCE query too. The
    # flat path asked the query-router for MEMBER_DISCOVERY_LIMIT (100,000)
    # distinct values and then discarded everything past ``page_limit``, so an
    # unrestricted MDSCHEMA_MEMBERS ran one unbounded `SELECT DISTINCT ...
    # ORDER BY` per dimension to throw most of each result away. Ask for one
    # more than the page so the response can still show the overflow and log
    # the truncation — the Bug-5436a contract that truncation is never silent.
    # A specific-member lookup keeps the uncapped fetch (a member past the page
    # boundary must still resolve), and the cache key carries the bound so a
    # capped value is never served to an uncapped caller.
    flat_fetch_limit = (page_limit + 1) if apply_flat_cap else None

    def _flat_member_result(result: dict[str, Any], *, log: bool, dname: str) -> dict[str, Any]:
        """Bound a browse and require a complete sibling domain for legacy names."""
        if resolve_legacy_member and (result.get("complete") is not True or result.get("truncated")):
            raise XmlaMetadataUnavailableError("Legacy member discovery requires complete member metadata.")
        if not apply_flat_cap:
            return result
        members = result.get("members")
        if isinstance(members, list) and len(members) > page_limit:
            if log:
                logger.warning(
                    "Member discovery for model=%s dimension=%s returned %d "
                    "members; emitting the bounded first page of %d "
                    "(raise XMLA_MEMBER_PAGE_LIMIT if a full browse list is "
                    "required for this dimension).",
                    model_id, dname, len(members), page_limit,
                )
            # Bug-6623 (4): mark the page so the Discover response can tell
            # the client the list is incomplete, not only the server log.
            return {**result, "members": members[:page_limit], "truncated": True}
        if result.get("complete") is False:
            # Bug-11668: the owner says more members exist even within the page.
            return {**result, "truncated": True}
        return result

    tasks = []
    dim_names = []
    dim_is_hier: list[bool] = []
    cache_keys: list[str | None] = []
    member_data: dict[str, dict[str, Any]] = {}
    for d in dims_to_fetch:
        dname = d.get("name", "")
        if not dname:
            continue
        is_hier = d.get("source") == "hierarchy"
        # Bug-6602: the cache key is scoped by persona AND per-caller principal
        # (security contexts). Flat dimensions enumerate the whole level
        # irrespective of the member/level restriction, so their shape does not
        # vary by member/level/tree-op the way a hierarchy's does — it varies
        # only by the fetch bound (Bug-9865, below). Hierarchy dimensions vary
        # by member/level/tree-op.
        # Bug-9865: the flat value is no longer always the full level — a
        # browse now fetches only the bounded page — so the bound is part of
        # the key (see _discover_member_cache_key).
        ckey = _discover_member_cache_key(
            model_id=model_id, persona_id=persona_id, freshness_key=freshness_key,
            principal_key=principal_key, dimension=d,
            member_filter=member_filter, level_filter=level_filter,
            tree_op=tree_op, flat_fetch_limit=flat_fetch_limit,
        ) if freshness_key else None
        identity = hierarchy_unique_name_for(d)
        cached = member_cache.get_member_data(ckey) if ckey is not None else None
        if cached is not None:
            if not is_hier:
                member_data[identity] = _flat_member_result(cached, log=False, dname=dname)
            else:
                member_data[identity] = cached
            continue
        dim_names.append(identity)
        dim_is_hier.append(is_hier)
        cache_keys.append(ckey)
        if is_hier:
            # Bug-5424: persona_id is now threaded through to
            # get_hierarchy_preview so the model-service applies both
            # hierarchy/level visibility and row-level security
            # filtering when previewing members under a persona.
            tasks.append(
                _load_hierarchy_member_data(
                    model_id=model_id,
                    project_id=project_id,
                    dimension=d,
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    restrictions=norm,
                    persona_id=persona_id,
                )
            )
        else:
            tasks.append(get_dimension_members(
                model_id, d.get("session_source_name") or dname, tenant_slug, jwt_token,
                persona_id=persona_id,
                limit=flat_fetch_limit,
            ))

    if not tasks:
        return member_data

    # Bug-9865: bound the fan-out. An unrestricted MDSCHEMA_MEMBERS browses
    # EVERY dimension, and the previous unbounded ``gather`` launched one
    # model-service preview per dimension at once (111 on the demo technical
    # catalog). The tenant connection pool is TENANT_DB_POOL_SIZE (default 2),
    # so the surplus requests sat on the pool until SQLAlchemy's pool timeout
    # and came back 500: the Discover's wall clock was set by that timeout, not
    # by the work, and every timed-out dimension silently disappeared from the
    # rowset (the same request returned 101k-131k rows run to run). Running the
    # fetches through a semaphore sized just above the pool keeps the pool
    # saturated without queueing anything to death, so the request is both
    # faster and deterministic. A restricted Discover already narrows
    # ``dims_to_fetch`` to one dimension (Bug-6602) and is unaffected.
    _limit = max(1, int(_get_settings().XMLA_MEMBER_FETCH_CONCURRENCY))
    _sem = asyncio.Semaphore(_limit)
    _elapsed: list[float] = [0.0] * len(tasks)

    async def _bounded(idx, coro):
        async with _sem:
            _t0 = _time.perf_counter()
            try:
                return await coro
            finally:
                _elapsed[idx] = _time.perf_counter() - _t0

    results = await asyncio.gather(
        *[_bounded(i, t) for i, t in enumerate(tasks)], return_exceptions=True
    )
    if logger.isEnabledFor(logging.DEBUG):
        _slowest = sorted(zip(_elapsed, dim_names), reverse=True)[:10]
        logger.debug(
            "Member discovery fetched %d dimensions at concurrency %d "
            "(Bug-9865); slowest: %s",
            len(dim_names), _limit,
            ", ".join(f"{n}={s:.2f}s" for s, n in _slowest),
        )
    failed: list[str] = []
    for dname, is_hier, ckey, result in zip(dim_names, dim_is_hier, cache_keys, results):
        if isinstance(result, AmbiguousMemberKeyPath):
            raise result
        if not isinstance(result, dict):
            # Bug-9865: a failed fetch used to drop the dimension from the
            # rowset with no trace on this path (only the hierarchy branch
            # logged, and never with the resulting row-count loss). Record it so
            # an incomplete member rowset is visible instead of looking like a
            # dimension that legitimately has no members.
            failed.append(dname)
            continue
        # Cache under a key that carries the fetch bound (Bug-9865): a browse
        # stores its bounded page, a specific-member lookup stores the full
        # level, and the two never share an entry. The page SLICE is still a
        # per-request presentation step applied below, so the overflow row the
        # bound deliberately leaves in place can be seen and logged.
        if ckey is not None and not is_hier and is_specific_member and isinstance(result.get("members"), list):
            # Part of the cached value, so it shares that entry's key (model
            # version and policy, persona, caller) and ends with it.
            result = {**result, "member_lookup": FlatMemberLookup(result["members"])}
        member_data[dname] = result if is_hier else _flat_member_result(result, log=True, dname=dname)
        if ckey is not None:
            member_cache.put_member_data(ckey, result)
    if failed:
        logger.warning(
            "Member discovery for model=%s could not fetch %d of %d dimensions "
            "(%s); refusing to serve an incomplete member rowset. Check the "
            "model-service logs — a connection-pool "
            "timeout here means XMLA_MEMBER_FETCH_CONCURRENCY (%d) is too high "
            "for TENANT_DB_POOL_SIZE.",
            model_id, len(failed), len(dim_names),
            ", ".join(failed[:10]) + ("..." if len(failed) > 10 else ""),
            _limit,
        )
        raise XmlaMetadataUnavailableError(
            "Required member metadata is temporarily unavailable."
        )
    return member_data


# MS-SSAS 2.2.4.1.5.2 (xmla-x:Messages): the namespace of the Messages block
# every result root may carry, and the general warning code it is sent with.
_XMLA_EXCEPTION_NS = "urn:schemas-microsoft-com:xml-analysis:exception"
_XMLA_WARNING_CODE = 0
_ROOT_CLOSE = "</root>"


def _messages_xml(warnings: list[str] | tuple[str, ...]) -> str:
    """The XMLA ``Messages`` block carrying one ``Warning`` per message (empty
    when there is none).

    Shape per MS-SSAS 2.2.4.1.5.2 and Analysis Services' own output: the block
    is in the exception namespace and each ``Warning`` carries its text in
    attributes. It belongs INSIDE the result ``root``; place it with
    :func:`_with_root_messages`, never beside ``return``.
    """
    if not warnings:
        return ""
    msgs = "".join(
        f'<Warning WarningCode="{_XMLA_WARNING_CODE}" '
        f'Description="{_escape_xml(w)}" '
        'Source="Tessallite XMLA Gateway" HelpFile=""/>'
        for w in warnings
    )
    return f'<Messages xmlns="{_XMLA_EXCEPTION_NS}">{msgs}</Messages>'


def _with_root_messages(result_xml: str, messages_xml: str) -> str:
    """Place a ``Messages`` block as the last child of the result ``root``.

    Bug-10928: the rowset and dataset result types end with an optional
    ``Messages`` element inside ``root`` (MS-SSAS 2.2.4.1.1, 2.2.4.1.2). A
    block placed after ``return`` is outside the response schema and Excel
    rejects the whole answer.
    """
    if not messages_xml:
        return result_xml
    head, sep, tail = result_xml.rpartition(_ROOT_CLOSE)
    if not sep:
        raise ValueError("XMLA result has no root element to carry messages")
    return f"{head}{messages_xml}{sep}{tail}"


def _member_truncation_messages(
    member_data: dict[str, Any] | None, dimensions: list[dict[str, Any]] | None = None,
) -> str:
    """Bug-6623 (4): a capped member browse says so in the response.

    The first-page cap (``XMLA_MEMBER_PAGE_LIMIT``) used to be visible only in
    the server log, so a client showed the first page as if it were the whole
    list. Uses the same ``Messages``/``Warning`` form the DRILLTHROUGH row cap
    already returns.
    """
    # Member data is keyed by hierarchy unique name; the message names the field.
    names = {
        hierarchy_unique_name_for(dimension): str(dimension.get("name") or "")
        for dimension in dimensions or () if dimension.get("name")
    }
    truncated = sorted(
        names.get(identity, identity) for identity, data in (member_data or {}).items()
        if isinstance(data, dict) and data.get("truncated")
    )
    return _messages_xml([
        f"The member list for '{name}' shows only the first "
        f"{_member_page_limit():,} members; more members exist. "
        "Use a filter or search to reach the others."
        for name in truncated
    ])


# Set functions whose result is a SELECTION of a level's members, not the level.
_MEMBERSHIP_SET_FUNCTIONS = frozenset({
    "topcount", "bottomcount", "toppercent", "bottompercent",
    "topsum", "bottomsum", "filter", "nonempty",
})


def _axis_has_call(expr: str, names: frozenset[str]) -> bool:
    """True when one of the named calls appears in the parsed axis expression."""
    parsed = parse_mdx_expression(expr)
    if parsed.has_error:
        # On an expression this parser cannot classify, do not add members that
        # may lie outside the client's requested set.
        return True
    return any(
        node.kind == "call" and node.name.casefold() in names
        for node in parsed.walk()
    )


def _axis_has_membership_function(expr: str) -> bool:
    """True when a parser-owned call selects a finite axis member set."""
    return _axis_has_call(expr, _MEMBERSHIP_SET_FUNCTIONS)


def _axis_level_columns(
    expr: str, dim: str, level_dim_map: dict[str, dict[str, str]],
) -> tuple[list[str], set[str]]:
    """The key columns of the members *expr* lists on *dim*, ancestors first, and
    every column whose filter shortens that list: the hierarchy's own levels, or
    the field itself when no hierarchy level is named."""
    for reference in expression_references(expr):
        names = [segment.text.casefold() for segment in reference.node.segments if segment.kind == "name"]
        levels = (list(level_dim_map.get(names[1], {}).values())
                  if len(names) > 1 and names[0] != "dimensions" else [])
        if dim in levels:
            return levels[:levels.index(dim) + 1], set(levels)
    return [dim], {dim}


async def _restore_empty_axis_members(
    *,
    dax_statement: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    measures_meta: list[dict[str, Any]],
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    persona_id: str | None = None,
    caption_columns: dict[str, str] | None = None,
    calc_members: list[Any] | None = None,
    model_slug: str = "",
    execute=None,
    read_member_domain,
    report_filters: dict[str, list[str]] | None = None,
    complete: bool = False,
    rollups: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Bug-6658 (F-002-04): restore zero-fact axis members when NON EMPTY is absent.

    SSAS's "Show items with no data" renders every member of an axis level, even
    ones with no facts, unless NON EMPTY prunes them. The fact-driven GROUP BY the
    translator emits only returns members present in facts, so a plain (no
    NON EMPTY) axis previously rendered identically to a NON EMPTY one — silently
    dropping zero-activity members.

    This fetches the member domain for each axis dimension whose axis omits
    NON EMPTY and unions the ABSENT members into ``rows`` with empty (NULL) measure
    cells, so the member appears with blank cells. NON EMPTY thereby becomes an
    explicit pruning operation (keep the fact-driven behaviour) rather than the
    only behaviour.

    An axis that crosses several sets holds every combination of their members
    (Bug-19547). A set whose members the query chose (a ranking, a filter, a list
    of tuples) takes part with the members it returned. The combinations are
    counted before they are built, and more than the result row limit are refused.
    *rollups* are the fields with totals; *rows* are their detail.
    """
    if not rows and not columns:
        return rows
    if not model_id:
        return rows

    col_expr = _mdx_axis_expr(dax_statement, 0)
    row_expr = _mdx_axis_expr(dax_statement, 1)

    # Resolve the axis dim columns present in the result, per axis.
    def _axis_dims(expr: str) -> list[str]:
        return _mdx_extract_dimensions(
            expr, dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )

    measure_names = {str(m.get("name") or "") for m in measures_meta if m.get("name")}
    result_measures = [c for c in columns if c in measure_names]

    # Fable R1 F3: an explicit enumerated member set on an axis (e.g.
    # ``{[Product].&[A],[Product].&[B]}`` ON ROWS) restricts the level to exactly
    # those members. Restoration must NOT add back filtered-out members, so exclude
    # dims whose axis carries an explicit member filter.
    axis_text = _mdx_axis_expr(dax_statement, 0) + " " + _mdx_axis_expr(dax_statement, 1)
    axis_member_filters = _mdx_extract_axis_member_filters(
        axis_text, dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
        calc_members=calc_members,
    )
    filtered_dims = _member_filter_dimensions(axis_member_filters)
    # A calculated member is not in the model's member list.
    calculated = any(calc.dim_name.casefold() not in ("", "measures") for calc in calc_members or [])

    # The sets that each axis crosses, with their fields. A hierarchy with totals
    # is named by its lowest level.
    def _rollup_path(axis: int, expr: str) -> list[str]:
        owners = {
            node.text[:node.segments[1].end - node.start].casefold()
            for node in (reference.node for reference in expression_references(expr)) if len(node.segments) > 1
        }
        return next((
            path for hierarchy in rollups or []
            if hierarchy.axis == axis and hierarchy.mdx_unique_name.casefold() in owners
            for path in [[level.dim_name for level in hierarchy.levels]] if set(path) <= set(columns)
        ), [])

    def _set_dims(axis: int, expr: str) -> list[str]:
        return _rollup_path(axis, expr)[-1:] or [d for d in _axis_dims(expr) if d in columns]

    parts: dict[int, list[tuple[str, list[str]]]] = {}
    sorted_axes: set[int] = set()
    for axis, expr in ((0, col_expr), (1, row_expr)):
        sets, is_sorted = crossed_sets(expr)
        crossed = [(text, found) for text in sets if (found := _set_dims(axis, text))]
        parts[axis] = crossed if len(crossed) > 1 else [(expr, _set_dims(axis, expr))]
        if is_sorted and len(crossed) > 1:
            sorted_axes.add(axis)
    col_dims, row_dims = (list(dict.fromkeys(d for _, dims in parts[axis] for d in dims)) for axis in (0, 1))
    if report_filters is None:
        report_filters = _mdx_report_filter_scope(
            dax_statement, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
        )[0]

    # A written list of members of one level, also one that Head, Tail, Subset or
    # Order left, keeps its members without data: its own filter bounds the read
    # (Bug-19663).
    written: dict[str, dict[str, list[str]]] = {}
    written_counts: dict[str, int] = {}
    for expr, dims, other_dims in (
        (expr, dims, row_dims if axis == 0 else col_dims) for axis in (0, 1) for expr, dims in parts[axis]
    ):
        members = [] if calculated else _enumerated_tuples(f"{{{expr}}}") or []
        # No All member and no tuple among them.
        if len(set(dims) - set(other_dims)) == 1 and members and all(
            not member.startswith("(") and parse_member_uname(member)[2] not in ("all", "measure") for member in members
        ):
            written_counts[dims[0]] = len(set(members))
            written[dims[0]] = _mdx_extract_axis_member_filters(
                expr, dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )

    # Only the dims on an axis that OMITS NON EMPTY and has no explicit member
    # filter, or is a written list, are eligible for restoration.
    # Bug-9883: nor on an axis whose set is a Top-N / Filter selection. Those
    # functions DEFINE the membership (TopCount(..., 5, m) is five members with
    # or without NON EMPTY); restoring the level's other members turned a
    # five-member named set into the whole level, so Excel's HEAD/COUNT over
    # the set were wrong.
    open_axes = [
        axis for axis, dims in ((0, col_dims), (1, row_dims)) if dims and not _mdx_axis_has_non_empty(dax_statement, axis)
    ]
    crossed_axes = [
        axis for axis in open_axes if len(parts[axis]) > 1 and not calculated
    ]
    axis_of = {d: (axis, expr) for axis in (0, 1) for expr, dims in parts[axis] for d in dims}
    eligible = [
        dims[0] for axis in open_axes if len(parts[axis]) == 1 or axis in crossed_axes for expr, dims in parts[axis]
        if len(dims) == 1 and not _axis_has_membership_function(expr)
        and (dims[0] in written or not {dims[0], *_rollup_path(axis, expr)} & filtered_dims)
        and not (calculated and _rollup_path(axis, expr))
    ]
    if not eligible and not crossed_axes:
        return rows

    # Fable R1 F4: to avoid injecting a phantom "(blank)" member on the OTHER
    # axis (build_real_execute_response normalises None -> "(blank)" for all dim
    # cols), restored rows are synthesised against each EXISTING other-axis member
    # rather than setting other dims to None. For a measures-only other axis (no
    # dims), one empty-cell row per restored member suffices.
    from shared.typed_member_ref import (
        decode_member_source_value, encode_jsonb_member_key_token,
    )
    dim_types = _dim_type_map_from_meta(dimensions_meta)

    def typed_axis_value(dim: str, value: Any) -> Any:
        return decode_member_source_value(value, dim_types.get(dim))

    def typed_axis_identity(dim: str, value: Any) -> str:
        if str(dim_types.get(dim) or "").strip().casefold() == "jsonb":
            return encode_jsonb_member_key_token(value)
        return encode_member_key_token(value)

    from src.dax.mdx_execute import caption_companion_columns

    captioned_dims = caption_companion_columns(columns, caption_columns)
    # A level below the first is identified by its ancestors' keys as well. Only
    # the filters on the hierarchy's own columns shorten its list (Bug-19637).
    level_columns = {
        dim: _axis_level_columns(expr, dim, hierarchy_level_dim_map) for dim, (_axis, expr) in axis_of.items()
    }
    paths = {dim: path if set(path) <= set(columns) else [dim] for dim, (path, _own) in level_columns.items()}
    # Two axes that share a column: the lower level brings the members of both, and
    # none where the other axis has a list of its own, which would grow by them.
    listed = {d for d, (_axis, expr) in axis_of.items() if d in filtered_dims or _axis_has_membership_function(expr)}
    eligible = [
        dim for dim in eligible
        if not any(d != dim and d in paths[dim] and axis_of[d][0] != axis_of[dim][0] for d in listed)
        and not any(dim in paths[other] and axis_of[other][0] != axis_of[dim][0] for other in eligible)
    ]
    keys = set(columns) - set(captioned_dims.values())
    axis_columns = {
        axis: list(dict.fromkeys(key for _, dims in parts[axis] for d in dims for key in paths[d])) for axis in (0, 1)
    }
    if crossed_axes and (keys & {str(d.get("name") or "") for d in dimensions_meta}) - {
        *axis_columns[0], *axis_columns[1],
    }:
        logger.debug("Members without data are not added: a result column belongs to no set of the axes.")
        eligible = [dim for dim in eligible if axis_of[dim][0] not in crossed_axes]
        crossed_axes = []
    if complete and len(eligible) == 1 and keys == set(paths[eligible[0]]) and (
        _member_filter_dimensions(report_filters) <= level_columns[eligible[0]][1]
    ):
        return rows  # They answer the member request itself: the read below would return them again.

    def list_filters(dim: str) -> dict[str, list[str]]:
        own = dict(written.get(dim, {}))
        try:
            report = _member_domain_filters(report_filters, level_columns[dim][1])
        except ValueError:
            return own  # A range or an exclusion over other columns too says nothing about one member.
        _merge_mdx_member_filter_scope(own, report, context="listed members")
        return own

    def identity_of(fields: list[str], row: dict[str, Any]) -> tuple[str, ...]:
        return tuple(typed_axis_identity(key, typed_axis_value(key, row.get(key))) for key in fields)

    def distinct(fields: list[str]) -> dict[tuple[str, ...], dict[str, Any]]:
        """The distinct members that the rows hold on these fields, in row order."""
        seen: dict[tuple[str, ...], dict[str, Any]] = {}
        shown = fields + [captioned_dims[field] for field in fields if field in captioned_dims]
        for r in rows:
            seen.setdefault(identity_of(fields, r), {field: r.get(field) for field in shown})
        return seen

    def returned_coordinates(axis: int) -> list[dict[str, Any]]:
        """The distinct members that the rows hold on the other axis."""
        others = [key for key in axis_columns[1 - axis] if key not in axis_columns[axis]]
        return list(distinct(others).values()) if others else [{}]  # one empty row per restored member

    # Bug-8377: a restored member of a captioned dimension (the router returned
    # its caption companion; Bug-10627: hierarchy levels only) gets its caption
    # from the member catalogue, like the fact rows beside it.
    members_of: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
    for dim in eligible:
        present = distinct(paths[dim])
        if len(present) == written_counts.get(dim):
            continue  # Every listed member has data.
        domain = await read_member_domain(
            dim, paths[dim], list_filters(dim),
        )
        domain_caption = (domain.get("caption_columns") or {}).get(dim)
        found: dict[tuple[str, ...], dict[str, Any]] = {}
        for member in domain["rows"]:
            # Keep the key in transport form until the Execute decoder runs.
            fields = {key: member[key] for key in paths[dim]}
            if dim in captioned_dims and domain_caption:
                fields[captioned_dims[dim]] = member.get(domain_caption)
            found.setdefault(identity_of(paths[dim], member), fields)
        # Bug-9778: a set in an order of its own keeps it, before the members without data.
        in_own_order = _axis_has_call(axis_of[dim][1], frozenset({"order"}))
        members_of[dim] = {**present, **found, **present} if in_own_order else {**found, **present}

    max_rows = int(system_snapshot_get("result.max_rows"))

    def refuse_above_limit(count: int) -> None:
        if count > max_rows:
            raise ValueError(
                f"Showing items with no data gives {count} combinations or more, above the limit of {max_rows} rows. "
                "Filter the fields, use fewer of them, or hide the items with no data."
            )

    def combinations(axis: int) -> list[dict[str, Any]]:
        """Every combination of the sets of an axis. Sets that share a column agree on it."""
        tuples: list[dict[str, Any]] = [{}]
        known: set[str] = set()
        for _expr, dims in parts[axis]:
            fields = list(dict.fromkeys(key for d in dims for key in paths[d]))
            shared = [field for field in fields if field in known]
            known.update(fields)
            matching: dict[tuple[str, ...], list[dict[str, Any]]] = {}
            for member in (members_of.get(dims[0]) or distinct(fields)).values():
                matching.setdefault(identity_of(shared, member), []).append(member)
            pairs = [(row, matching.get(identity_of(shared, row), ())) for row in tuples]
            refuse_above_limit(sum(len(members) for _, members in pairs))
            tuples = [{**row, **member} for row, members in pairs for member in members]
        return tuples

    restored: dict[int, list[dict[str, Any]]] = {}
    for axis in open_axes:
        candidates = combinations(axis) if axis in crossed_axes else [
            member for d in axis_of if axis_of[d][0] == axis for member in members_of.get(d, {}).values()
        ]
        present = distinct(axis_columns[axis])
        if missing := [row for row in candidates if identity_of(axis_columns[axis], row) not in present]:
            restored[axis] = missing

    if not restored:
        return rows
    # An empty-cell row for each position without one, so every member appears
    # with blank cells, in its place, and no phantom "(blank)" member beside it.
    tuples = [[*distinct(axis_columns[axis]).values(), *restored.get(axis, [])] or [{}] for axis in (0, 1)]
    positions = len(tuples[0]) * len(tuples[1])
    if not set(axis_columns[0]) & set(axis_columns[1]) and (crossed_axes or rollups and positions <= max_rows):
        refuse_above_limit(positions)
        fields = [*axis_columns[0], *axis_columns[1]]
        held = distinct(fields)
        added = [
            pair for column, row in product(*tuples) if identity_of(fields, pair := {**column, **row}) not in held
        ]
    else:
        crossings = [(members, returned_coordinates(axis)) for axis, members in restored.items()]
        # Bug-19667: where members without data meet, no returned row names either of
        # them. A calculation can have a value there.
        if (
            len(restored) == 2 and not set(axis_columns[0]) & set(axis_columns[1])
            and (not rows or any(calc.dim_name.casefold() in ("", "measures") for calc in calc_members or []))
        ):
            crossings.append((restored[0], restored[1]))
        refuse_above_limit(sum(len(members) * len(others) for members, others in crossings) if crossed_axes else 0)
        added = [{**member, **other} for members, others in crossings for member, other in product(members, others)]
    added = [{**dict.fromkeys([*columns, *result_measures]), **position} for position in added]
    if not added:
        return rows
    mathematical_members = _routed_mathematical_members(dax_statement, calc_members or [])
    if mathematical_members:
        from src.dax.mdx_mathematical_sql import restored_mathematical_sql

        if execute is None:
            raise ValueError("Restored mathematical cells require the governed request executor.")
        sql, key = restored_mathematical_sql(mathematical_members, result_measures, model_slug, len(added))
        result = await execute(model_id=model_id, sql=sql, tenant_slug=tenant_slug,
                                      jwt_token=jwt_token, protocol="jdbc", persona_id=persona_id)
        values = {row[key]: row for row in result.get("rows", [])}
        if result.get("truncated") or set(values) != set(range(len(added))):
            raise ValueError("Restored mathematical cells require a complete governed result.")
        for index, row in enumerate(added):
            for member in mathematical_members:
                row[member.name] = values[index][member.name]
    merged = list(rows) + added
    # Bug-9778: restored members belong in their catalogue position, not after
    # every fact row (2023 must not render after 2025). Members that the query
    # chose or sorted keep its order, and restored ones follow them.
    ranks: list[tuple[list[str], dict[tuple[str, ...], int]]] = []
    for axis in (1, 0):
        if axis in crossed_axes and axis in sorted_axes:
            fields = axis_columns[axis]
            order = [*distinct(fields), *(identity_of(fields, row) for row in restored.get(axis, []))]
            ranks.append((fields, {key: place for place, key in enumerate(order)}))
            continue
        for _expr, dims in parts[axis]:
            if len(dims) == 1 and dims[0] in members_of:
                ranks.append((paths[dims[0]], {key: place for place, key in enumerate(members_of[dims[0]])}))
            elif axis in crossed_axes:
                fields = list(dict.fromkeys(key for d in dims for key in paths[d]))
                ranks.append((fields, {key: place for place, key in enumerate(distinct(fields))}))

    def _catalogue_key(r: dict[str, Any]) -> tuple[int, ...]:
        return tuple(order.get(identity_of(fields, r), len(order)) for fields, order in ranks)

    merged.sort(key=_catalogue_key)
    return merged


def _model_metadata_cache_key(
    model_id: str, tenant_slug: str, jwt_token: str,
    persona_id: str | None, deployed_version_id: str | None,
    freshness_key: str = "",
) -> str:
    principal_key = member_cache.principal_fingerprint(jwt_token)
    return member_cache.metadata_key(
        tenant_slug=tenant_slug, model_id=model_id,
        principal_key=(
            f"{principal_key}\x01{persona_id or ''}\x01{deployed_version_id or ''}"
            f"\x01{freshness_key}"
        ),
        working_scope_key=query_scope_cache_identity(),
    )


async def _load_model_kpis_cached(
    *, model_id: str, project_id: str, tenant_slug: str, jwt_token: str,
    persona_id: str | None, deployed_version_id: str | None,
    freshness_key: str = "",
) -> list[dict[str, Any]]:
    """Reuse the XMLA metadata cache for the owner's deployed, persona-bound KPIs.

    The list is stored before rowset-specific eligibility filtering. This lets
    MDSCHEMA_MEASURES and MDSCHEMA_KPIS share one owner response while preserving
    their existing row builders and failure behavior.
    """
    key = None
    if freshness_key:
        key = _model_metadata_cache_key(
            model_id, tenant_slug, jwt_token, persona_id, deployed_version_id,
            freshness_key,
        ) + "\x00kpis"
        cached = member_cache.get_metadata(key)
        if cached is not None:
            return copy.deepcopy(cached)
    try:
        kpis = await get_model_kpis(
            model_id, tenant_slug, jwt_token, project_id=project_id,
            persona_id=persona_id,
        )
    except _discovery_httpx().HTTPStatusError as exc:
        if exc.response.status_code in (401, 403, 409):
            raise
        logger.warning("Could not read the deployed KPI catalogue: %s", exc)
        raise XmlaMetadataUnavailableError("The deployed KPI catalogue is unavailable.") from exc
    except Exception as exc:
        logger.warning("Could not read the deployed KPI catalogue: %s", exc)
        raise XmlaMetadataUnavailableError("The deployed KPI catalogue is unavailable.") from exc
    if not isinstance(kpis, list) or any(not isinstance(kpi, dict) for kpi in kpis):
        raise XmlaMetadataUnavailableError("Invalid KPI catalogue response.")
    if key:
        member_cache.put_metadata(key, copy.deepcopy(kpis))
    return kpis


async def _load_model_named_sets_cached(
    *, model_id: str, project_id: str, tenant_slug: str, jwt_token: str,
    persona_id: str | None, deployed_version_id: str | None,
    freshness_key: str = "",
) -> list[dict[str, Any]]:
    """Reuse the existing metadata cache after the owner's live identity check."""
    if not freshness_key:
        named_sets = await get_model_named_sets(
            model_id, tenant_slug, jwt_token, project_id=project_id,
            persona_id=persona_id,
        )
        if not isinstance(named_sets, list):
            raise XmlaMetadataUnavailableError("Invalid named-set catalogue response.")
        return named_sets
    key = _model_metadata_cache_key(
        model_id, tenant_slug, jwt_token, persona_id, deployed_version_id,
        freshness_key,
    ) + "\x00named-sets"
    cached = member_cache.get_metadata(key)
    if cached is not None:
        return copy.deepcopy(cached)
    named_sets = await get_model_named_sets(
        model_id, tenant_slug, jwt_token, project_id=project_id,
        persona_id=persona_id,
    )
    if not isinstance(named_sets, list):
        raise XmlaMetadataUnavailableError("Invalid named-set catalogue response.")
    member_cache.put_metadata(key, copy.deepcopy(named_sets))
    return named_sets


async def _load_model_metadata_cached(
    *,
    model_id: str,
    project_id: str,
    tenant_slug: str,
    jwt_token: str,
    persona_id: str | None = None,
    deployed_version_id: str | None = None,
    freshness_key: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch ``(measures, dimensions, hierarchy_defs)`` for a model, short-TTL
    cached and shared by every XMLA metadata consumer (Bug-6602).

    Excel / Power BI / "Analyze in Excel" burst dozens of Discover AND
    Execute/DMV requests during connect; each otherwise re-fetched measures +
    dimensions + hierarchies-with-levels (three model-service reads, each bound
    through the query router). The cache is keyed by (tenant, model, PRINCIPAL fingerprint,
    persona_id): the model-service list endpoints auto-resolve the caller's
    persona from the JWT and apply persona allow-list + CLS
    restricted-column trimming BEFORE responding
    (``resolve_effective_persona`` / Bug-6141), so the lists are
    caller-DEPENDENT — an admin-primed unfiltered snapshot must never be served
    to a restricted viewer, nor a viewer-primed trimmed snapshot to an admin
    (Bug-6602 / Fable F-1). The per-caller fingerprint isolates security
    contexts while a single caller's connect burst still de-duplicates (same
    JWT), preserving the N+1 elimination. The deployed version is also part of
    the key so a newly deployed description snapshot cannot reuse the prior
    version's metadata. The gateway intersects these identities with the
    router's bound field surface after this returns. Deep
    copies are returned (and stored) so a caller's in-place edit — including
    nested ``levels`` lists on hierarchy defs — can never poison the snapshot.

    Bug-6628: ``persona_id`` is forwarded to the model-service metadata
    endpoints (same shape as the Bug-6263 named-sets fix). Without it,
    ``resolve_effective_persona`` 403s for multi-persona users ('multiple
    personas — select one') and the metadata swallowed into empty lists
    makes Excel show an empty model. persona_id is included in the cache
    key so different persona views for the same principal are not mixed.

    Glossary overrides come from the caller's field surface alongside its
    current visibility verdict. Keep them out of this metadata cache.

    Required metadata is atomic: if any measures, dimensions, or hierarchy
    fetch fails, no partial catalogue is returned or cached. Callers convert
    ``XmlaMetadataUnavailableError`` into a retryable XMLA Server fault so BI
    clients cannot mistake missing fields for a valid model definition.

    Bug-6628 fail-loud: an ``httpx.HTTPStatusError`` with status 403 is NOT
    swallowed — it is re-raised so the caller surfaces a proper XMLA fault
    instead of silently degrading to an empty catalogue.
    """
    import httpx as _httpx  # local import to avoid top-level dep

    # F-1: scope the cache to the calling principal — the model-service filters
    # the lists by the JWT-auto-resolved persona/CLS, so a shared (tenant, model)
    # entry would leak one persona's visible NAMES to another within the TTL.
    # Bug-6628: persona_id is part of the key so connecting to modelx_business
    # and modelx_technical within one session gets separate cached snapshots.
    meta_key = _model_metadata_cache_key(
        model_id, tenant_slug, jwt_token, persona_id, deployed_version_id,
        freshness_key,
    )
    cached = member_cache.get_metadata(meta_key) if freshness_key else None
    if cached is not None:
        _m, _d, _h = cached
        return copy.deepcopy(_m), copy.deepcopy(_d), copy.deepcopy(_h)
    measures: list[dict[str, Any]] = []
    raw_dimensions: list[dict[str, Any]] = []
    hierarchy_defs: list[dict[str, Any]] = []
    scope_token = None
    if deployed_version_id:
        # Metadata and its cache entry must describe the same deployment.
        scope = xmla_query_scope.get()
        scope_token = xmla_query_scope.set({
            **scope,
            "deployed_versions": {
                **scope.get("deployed_versions", {}), model_id: str(deployed_version_id),
            },
        })
    try:
        measures = await get_model_measures(
            model_id, tenant_slug, jwt_token, project_id=project_id,
            persona_id=persona_id,
        )
        raw_dimensions = await get_model_dimensions(
            model_id, tenant_slug, jwt_token, project_id=project_id,
            persona_id=persona_id,
        )
        hierarchy_defs = await get_model_hierarchies(
            model_id, tenant_slug, jwt_token, project_id=project_id,
            include_details=True, persona_id=persona_id,
        )
    except _httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise
        logger.warning("Required XMLA model metadata fetch failed: %s", exc)
        raise XmlaMetadataUnavailableError(
            "Required model metadata is temporarily unavailable."
        ) from exc
    except Exception as exc:
        logger.warning("Required XMLA model metadata fetch failed: %s", exc)
        raise XmlaMetadataUnavailableError(
            "Required model metadata is temporarily unavailable."
        ) from exc
    finally:
        if scope_token is not None:
            xmla_query_scope.reset(scope_token)

    for item in (*measures, *raw_dimensions):
        item.pop("effective_description", None)

    if freshness_key:
        member_cache.put_metadata(
            meta_key,
            (
                copy.deepcopy(measures),
                copy.deepcopy(raw_dimensions),
                copy.deepcopy(hierarchy_defs),
            ),
        )
    return measures, raw_dimensions, hierarchy_defs


async def _load_bound_model_metadata(
    *, model_id: str, project_id: str, tenant_slug: str, jwt_token: str,
    persona_id: str | None, deployed_version_id: str | None, freshness_key: str,
    **surface_options: Any,
) -> tuple[Any, Any, bool]:
    """Read a model's metadata and the caller's bound field surface together.

    Returns ``(metadata, surface, reusable)``; a failed read is returned as its
    exception. Both reads may reuse a copy proved current by ``freshness_key``.
    ``reusable`` is false when the router says that key does not cover the
    surface: an operand model's policy can change without advancing the home
    model's revision, so the metadata is then read live to agree with it.
    """
    request = {
        "model_id": model_id, "project_id": project_id, "tenant_slug": tenant_slug,
        "jwt_token": jwt_token, "persona_id": persona_id,
        "deployed_version_id": deployed_version_id,
    }
    freshness = {"freshness_key": freshness_key} if freshness_key else {}
    metadata, surface = await asyncio.gather(
        _load_model_metadata_cached(**request, **freshness),
        get_model_field_surface(
            model_id, jwt_token, persona_id=persona_id,
            deployed_version_id=deployed_version_id, **freshness, **surface_options,
        ),
        return_exceptions=True,
    )
    reusable = bool(freshness_key)
    if (reusable and isinstance(surface, dict)
            and surface.get("cacheable_with_model_revision") is False):
        reusable = False
        try:
            metadata = await _load_model_metadata_cached(**request)
        except Exception as exc:
            metadata = exc
    return metadata, surface, reusable


def _apply_glossary_descriptions(
    measures: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    surface: dict[str, Any],
) -> None:
    descriptions = surface.get("glossary_descriptions", {})
    for family, rows in (("measures", measures), ("dimensions", dimensions)):
        overrides = descriptions.get(family, {})
        for row in rows:
            row["effective_description"] = overrides.get(str(row.get("id")))


async def _handle_discover(
    method_el: ET.Element,
    tenant_slug: str,
    jwt_token: str,
    endpoint_url: str = "",
    session_id: str = "",
) -> Response:
    # Repeated metadata rowsets check live freshness before reusing metadata.
    # Catalogue rowsets enumerate the live tenant listing on every request.
    request_type = (_find_text(method_el, "RequestType") or "").upper()
    repeat_rowset = bool(_parse_properties(method_el).get("Catalog")) and request_type not in {
        "MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS",
    }
    token = _listing_is_hint.set(repeat_rowset)
    views_token = _resolved_catalogue_views.set({})
    try:
        return await _handle_discover_impl(
            method_el, tenant_slug, jwt_token, endpoint_url, session_id,
        )
    except AmbiguousMemberKeyPath as exc:
        return _soap_fault(str(exc), "Client")
    except MDXParserUnavailableError:
        if request_type == "MDSCHEMA_SETS":
            return _named_set_catalogue_unavailable_fault()
        raise
    finally:
        _listing_is_hint.reset(token)
        _resolved_catalogue_views.reset(views_token)


async def _resolve_fresh_model(
    catalog: str, tenant_slug: str, jwt_token: str,
) -> tuple[str | None, str, dict[str, Any] | None, str | None, str, str]:
    """Validate a cached lookup hint with one live model-service read."""
    import httpx as _httpx

    model_id, project_id, persona, version = await _resolve_model_id(
        catalog, tenant_slug, jwt_token,
    )
    for attempt in range(2):
        if not model_id:
            if not _listing_is_hint.get() or attempt:
                return model_id, project_id, persona, version, "", ""
            _listing_is_hint.set(False)
            model_id, project_id, persona, version = await _resolve_model_id(
                catalog, tenant_slug, jwt_token,
            )
            continue
        model_id, project_id, persona, version = await _apply_catalog_scope(
            model_id, project_id, persona, version, tenant_slug, jwt_token,
        )
        if not version:
            return model_id, project_id, persona, version, "", ""
        try:
            # Identity at T permits the same rowset an uncached Discover starting at T loads.
            freshness = await get_kpi_catalogue_freshness(
                model_id, project_id, tenant_slug, jwt_token,
                persona_id=(str(persona["id"]) if persona
                            else ((xmla_query_scope.get() or {}).get("model_personas") or {}).get(model_id)),
            )
        except _httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise
            if exc.response.status_code != 404:
                raise XmlaMetadataUnavailableError("Live catalogue identity unavailable") from exc
            freshness = None
        except Exception as exc:
            raise XmlaMetadataUnavailableError("Live catalogue identity unavailable") from exc
        listed = await list_all_models_for_tenant(tenant_slug, jwt_token)
        candidate = next((m for m in listed if str(m.get("id", "")).casefold()
                          == str(model_id).casefold()), None)
        valid = bool(
            freshness and candidate
            and str(freshness.get("model_id", "")).casefold() == str(model_id).casefold()
            and freshness.get("deployed_version_id") == version
            and freshness.get("model_slug") == candidate.get("slug")
            and isinstance(freshness.get("project_slug"), str)
            and freshness.get("project_slug") == candidate.get("project_slug")
            and str(candidate.get("project_id", "")) == str(project_id)
            and (persona is None or freshness.get("persona_slug") == persona.get("slug"))
            and isinstance(freshness.get("status"), str)
            and freshness["status"].lower() != "disabled"
            and isinstance(freshness.get("deploy_epoch"), int)
            and freshness.get("kpi_fingerprint")
            and (not model_cache_generation(candidate)
                 or model_cache_generation(freshness) == model_cache_generation(candidate))
        )
        if valid:
            revision = f"{version}:{freshness['deploy_epoch']}:{freshness['kpi_fingerprint']}"
            scope = xmla_query_scope.get() or {}
            member_revision = revision if (
                model_cache_generation(freshness) and freshness.get("member_cacheable") is True
                and not any(
                    model != model_id for field in ("model_personas", "model_fact_groups")
                    for model in (scope.get(field) or {})
                )
            ) else ""
            return model_id, project_id, persona, version, revision, member_revision
        if attempt:
            raise XmlaMetadataUnavailableError("Catalogue changed during the request")
        # A change invalidates the listing for this request. A new catalogue
        # may also have been absent from the cached listing altogether.
        _listing_is_hint.set(False)
        model_id, project_id, persona, version = await _resolve_model_id(
            catalog, tenant_slug, jwt_token,
        )
    raise XmlaMetadataUnavailableError("Catalogue identity unavailable")


async def _handle_discover_impl(
    method_el: ET.Element,
    tenant_slug: str,
    jwt_token: str,
    endpoint_url: str = "",
    session_id: str = "",
) -> Response:
    request_type = _find_text(method_el, "RequestType")
    if not request_type:
        return _soap_fault("RequestType element missing", "Client")

    properties = _parse_properties(method_el)
    catalog = properties.get("Catalog", "")
    logger.debug("xmla discover: type=%r catalog=%r", request_type, catalog)
    restrictions = _parse_restrictions(method_el)
    cube_restriction = (_normalize_restrictions(restrictions).get("CUBE_NAME") or [""])[0]
    session_definition = await session_cubes.lookup(session_id, catalog, cube_restriction)
    session_cube_name = None
    private_member_query = None
    private_names = None
    session_view_dimensions: list[dict[str, Any]] = []

    # Bug-XMLA-002 + Bug-XMLA-005 fix: validate the Catalog property at
    # the Discover entry point. Previously, an unknown catalog resolved
    # to ``model_id = None`` and the handler emitted an empty metadata
    # response, so Excel "connected" but then failed on the first real
    # MDX query with a confusing deferred error. We reject unknown
    # catalogs with a proper XMLA Fault so the connect handshake itself
    # fails fast and Excel surfaces "catalog not found" in its error UI.
    #
    # Exemption policy (Bug-XMLA-005):
    # - DISCOVER_DATASOURCES, MDSCHEMA_CATALOGS, DBSCHEMA_CATALOGS are
    #   legitimate catalog-listing requests. Passing a Catalog property
    #   narrows the result set; an unknown catalog returns an empty
    #   list rather than a fault. These are exempt.
    # - DISCOVER_PROPERTIES and DISCOVER_SCHEMA_ROWSETS used to be on
    #   the exemption list because they describe the server itself.
    #   BUT Excel's Connection.Open issues DISCOVER_PROPERTIES *with*
    #   the target Catalog in PropertyList — when the caller passes a
    #   non-empty catalog on these requests, they are implicitly
    #   asserting "I'm connecting to this catalog", and the handshake
    #   must fail fast if the catalog is unknown. So these are only
    #   exempt when the catalog is empty.
    _catalog_listing_requests = {
        "DISCOVER_DATASOURCES",
        "MDSCHEMA_CATALOGS",
        "DBSCHEMA_CATALOGS",
    }
    # Resolve model + persona from the catalog name.
    freshness_key = member_freshness_key = ""
    try:
        if _listing_is_hint.get() and catalog:
            (model_id, project_id, persona, deployed_version_id,
             freshness_key, member_freshness_key) = await _resolve_fresh_model(
                catalog, tenant_slug, jwt_token,
            )
        else:
            model_id, project_id, persona, deployed_version_id = await _resolve_model_id(
                catalog, tenant_slug, jwt_token,
            )
            if model_id:
                model_id, project_id, persona, deployed_version_id = await _apply_catalog_scope(
                    model_id, project_id, persona, deployed_version_id, tenant_slug, jwt_token,
                )

        if (
            catalog
            and model_id is None
            and request_type not in _catalog_listing_requests
        ):
            return _unknown_catalog_fault(catalog, tenant_slug, status_code=404)
        # A message without a catalogue was checked against the address's model
        # at the endpoint; Excel opens every connection with one.
        if catalog and not model_id and xmla_query_scope.get():
            await _apply_catalog_scope(model_id, project_id, persona, deployed_version_id, tenant_slug, jwt_token)
    except AmbiguousCatalogError as exc:
        # Bug-9825: refuse rather than pick. Serving one of several models
        # that share a slug is how a workbook silently binds to the wrong
        # project. The fault names the collision so the user can reconnect
        # using the qualified identity from the catalog list.
        logger.warning("Ambiguous catalog %r: %s", exc.catalog, exc.matches)
        return _soap_fault(str(exc))
    except XmlaMetadataUnavailableError:
        return _metadata_unavailable_fault()
    except _discovery_httpx().HTTPStatusError as exc:
        return _xmla_request_error(exc)
    is_technical_view = _persona_includes_hidden(persona)

    # Bug-6628: extract persona_id before the metadata cache call so the
    # model-service receives the resolved persona and does not trip
    # resolve_effective_persona's "select one" 403 for multi-persona users.
    # Previously persona_id was extracted only after the metadata fetch, so
    # the metadata call went without persona_id.
    persona_id = str(persona["id"]) if persona and persona.get("id") else None

    measures: list[dict[str, Any]] = []
    real_measures: list[dict[str, Any]] = []
    raw_dimensions: list[dict[str, Any]] = []
    hierarchy_defs: list[dict[str, Any]] = []
    discover_dimensions: list[dict[str, Any]] = []
    _all_models: list[dict[str, Any]] = []
    # These server-defined rowsets use neither model fields nor the router's
    # bound surface. A supplied catalog was still validated above.
    static_rowset = request_type.upper() in {
        "DISCOVER_PROPERTIES", "DISCOVER_SCHEMA_ROWSETS", "DISCOVER_LITERALS",
    }
    if model_id and not static_rowset:
        # Bug-6602 / F-1: the metadata is short-TTL cached per (tenant, model,
        # PRINCIPAL, persona_id) — NOT (tenant, model) alone. The model-service
        # list endpoints apply persona/CLS trimming before responding, so the
        # snapshot is caller-dependent and must never be shared across principals
        # or persona views. The router's bound field surface is applied below,
        # after this read. Kills the per-Discover
        # hierarchy-detail N+1 for a single caller's connect burst.
        # Bug-10602 (owner decision 2026-10-01): the catalogue advertises
        # hidden fields only on a persona that grants them (the technical
        # view). A persona-less caller gets the business view, as on
        # every other channel.
        bound_result, models_result = await asyncio.gather(
            _load_bound_model_metadata(
                model_id=model_id, project_id=project_id,
                tenant_slug=tenant_slug, jwt_token=jwt_token,
                persona_id=persona_id, deployed_version_id=deployed_version_id,
                freshness_key=freshness_key,
            ),
            list_all_models_for_tenant(tenant_slug, jwt_token),
            return_exceptions=True,
        )
        if isinstance(bound_result, BaseException):
            raise bound_result
        metadata_result, surface_result, reusable = bound_result
        if not reusable:
            freshness_key = member_freshness_key = ""
        if isinstance(metadata_result, XmlaMetadataUnavailableError):
            return _metadata_unavailable_fault()
        if isinstance(metadata_result, Exception):
            return _xmla_request_error(metadata_result)
        if isinstance(surface_result, Exception):
            if isinstance(surface_result, _discovery_httpx().HTTPStatusError) and (
                surface_result.response.status_code in (401, 403)
            ):
                return _xmla_request_error(surface_result)
            logger.warning("Governed field surface unavailable: %s", surface_result)
            return _metadata_unavailable_fault()
        measures, raw_dimensions, hierarchy_defs = _catalogue_metadata_from_field_surface(
            *metadata_result, surface_result,
        )
        real_measures = metadata_result[0]
        if isinstance(models_result, Exception):
            logger.warning("Failed to list tenant models: %s", models_result)
            if request_type.upper() == "MDSCHEMA_CUBES":
                return _trust_metadata_unavailable_fault()
        else:
            _all_models = models_result
        try:
            discover_dimensions = _build_discover_dimensions(raw_dimensions, hierarchy_defs)
        except Exception:
            logger.exception("Failed to build discover dimensions")
            return _metadata_unavailable_fault()

    # Fetch all tenant models once; reused for trust_meta lookup,
    # catalog enumeration, and persona enrichment below.
    if not model_id and not static_rowset:
        try:
            _all_models = await list_all_models_for_tenant(tenant_slug, jwt_token)
        except Exception as exc:
            logger.warning("Failed to list tenant models: %s", exc)
            return _metadata_unavailable_fault()

    trust_meta: dict[str, Any] = {}
    if model_id:
        for m in _all_models:
            if str(m.get("id", "")) == str(model_id):
                trust_meta = model_trust(m)
                break
        else:
            if request_type.upper() == "MDSCHEMA_CUBES" and getattr(_all_models, "failed_projects", ()):
                return _trust_metadata_unavailable_fault()

    # Field membership already comes from the persona star bind. A technical
    # catalogue also presents its surviving hidden fields as visible.
    if is_technical_view:
        def _unhide(item: dict[str, Any]) -> dict[str, Any]:
            return {**item, "is_hidden": False}

        raw_dimensions = [_unhide(d) for d in raw_dimensions]
        discover_dimensions = [_unhide(d) for d in discover_dimensions]

    # Owner decision 2026-09-27: these four model-trust metadata members are
    # available to every persona. They are protocol Info measures, outside the
    # model field identities returned by the router's star bind.
    measures = list(measures) + _build_trust_info_measures()

    if session_definition is not None and model_id and not static_rowset:
        try:
            source_slug = await _resolve_model_slug(catalog, model_id, tenant_slug, jwt_token)
            view, explicit_dimensions = await _bind_session_cube(
                session_definition[1], measures, discover_dimensions,
                namespace_measures=real_measures,
                model_id=model_id, model_slug=source_slug, jwt_token=jwt_token,
                persona_id=persona_id, deployed_version_id=deployed_version_id,
            )
            if request_type.upper() == "MDSCHEMA_MEMBERS":
                private_member_query = _prepare_session_cube_query(
                    view, raw_dimensions + explicit_dimensions, hierarchy_defs, source_slug,
                )
                # Excel sends back the SSAS names the view gave it.
                private_names = session_cube_names.GroupingNames(private_member_query)
                restrictions = private_names.restrictions(restrictions)
        except (ValueError, ModelSlugUnresolvedError) as exc:
            return _soap_fault(str(exc), "Client")
        measures, discover_dimensions = view.measures, view.dimensions
        session_cube_name = view.name
        session_view_dimensions = view.dimensions

    if not measures and not discover_dimensions and not model_id:
        logger.warning("No model found for catalog=%r tenant=%r", catalog, tenant_slug)

    # For catalog-enumeration requests, fetch all tenant models so the wizard
    # can show the real list of databases. Phase 8 persona-as-catalog: each
    # model is enriched with its personas so the row builders can emit one
    # catalog per persona alongside the business base.
    tenant_models: list[dict[str, Any]] | None = None
    # Bug-12978: a connected cube is already resolved above. Its row builder uses that
    # catalogue directly; enumerating every other model's views adds unrelated
    # governed binds to each Excel metadata refresh.
    if request_type.upper() in ("MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS") or (
        request_type.upper() == "MDSCHEMA_CUBES" and not catalog
    ):
        try:
            # Reuse the fresh owner listing above. Retry an empty or partial
            # listing so a transient failed project can still recover here.
            tenant_models = _all_models
            if not tenant_models or getattr(tenant_models, "failed_projects", ()):
                tenant_models = await list_models_for_tenant(tenant_slug, jwt_token)
            if getattr(tenant_models, "failed_projects", ()):
                return _metadata_unavailable_fault()
            requested_catalogs = _normalize_restrictions(restrictions).get("CATALOG_NAME", [])
            if model_id and catalog and (
                not requested_catalogs
                or all(value.casefold() == catalog.casefold() for value in requested_catalogs)
            ):
                # The catalogue was resolved above. Keep its persona/view
                # enumeration, without loading unrelated models on refresh.
                tenant_models = [m for m in tenant_models if str(m.get("id")) == str(model_id)]
            tenant_models = await _enrich_catalogue_models(
                tenant_models, tenant_slug, jwt_token,
            )
        except Exception as exc:
            logger.warning("Failed to list tenant models: %s", exc)
            return _metadata_unavailable_fault()

    # Bug-5189 / Bug-6628: persona_id extracted above (before the metadata
    # cache call) so member enumeration is scoped to the resolved persona.
    member_data = {}
    # Bug-9865: the member fetch and the rowset build are timed separately so
    # the [XMLA-DISCOVER] line below attributes a slow Discover to the source
    # fan-out or to the Python row builder without needing a profiler attached.
    _member_fetch_s = 0.0
    if (
        model_id
        and request_type.upper() == "MDSCHEMA_MEMBERS"
        and _member_discover_targets_one_field(restrictions, discover_dimensions)
    ):
        _t_fetch = _time.perf_counter()
        member_scope = xmla_query_scope.get()
        member_scope_token = xmla_query_scope.set({
            **member_scope,
            "deployed_versions": {
                **member_scope.get("deployed_versions", {}),
                str(model_id): str(deployed_version_id),
            },
        }) if deployed_version_id else None
        try:
            # A [Measures] self lookup has no source members. The row builder
            # produces its measure member directly from the bound measure list.
            member_name = (
                _normalize_restrictions(restrictions).get("MEMBER_UNIQUE_NAME")
                or [""]
            )[0]
            # So is a calculated member the session created on a field.
            if not member_name.startswith("[Measures].") and not isinstance(
                (parse_member_uname(member_name)[3] or [None])[-1], CalculatedGroupKey,
            ):
                member_data = await _load_discover_member_data(
                    model_id=model_id,
                    project_id=project_id,
                    dimensions=[dimension for dimension in discover_dimensions
                                if not dimension.get("session_source_dimension")],
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    restrictions=restrictions,
                    persona_id=persona_id,
                    freshness_key=member_freshness_key,
                )
            if private_member_query is not None:
                async def _discover_source_execute(**kwargs):
                    return await _execute_deployed_query(deployed_version_id, member_result=True, **kwargs)

                member_data.update(await private_member_query.member_data(
                    _discover_source_execute,
                    {"model_id": model_id, "tenant_slug": tenant_slug,
                     "jwt_token": jwt_token, "persona_id": persona_id,
                     "include_hidden": is_technical_view},
                    restrictions,
                ))
        except XmlaMetadataUnavailableError:
            return _metadata_unavailable_fault()
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        finally:
            if member_scope_token is not None:
                xmla_query_scope.reset(member_scope_token)
        _member_fetch_s = _time.perf_counter() - _t_fetch
    elif model_id and request_type.upper() in (
        "MDSCHEMA_DIMENSIONS", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_LEVELS",
    ):
        # Bug-9784 / Bug-11479: real cardinality estimates where a browse is
        # already cached; dimension rows use the same estimate as hierarchies.
        member_data = _cached_browse_member_data(
            model_id=model_id, persona_id=persona_id,
            jwt_token=jwt_token, dimensions=discover_dimensions,
            freshness_key=member_freshness_key,
        )

    named_sets: list[dict[str, Any]] = []
    kpis_list: list[dict[str, Any]] = []
    named_queries: list[dict[str, Any]] = []
    rowset = request_type.upper()
    # Dimension-only member browsing does not need the KPI catalogue.
    member_restrictions = _normalize_restrictions(restrictions)
    measure_members = rowset == "MDSCHEMA_MEMBERS" and all(
        value.casefold() == "[measures]" or value.casefold().startswith("[measures].")
        for restriction in ("MEMBER_UNIQUE_NAME", "HIERARCHY_UNIQUE_NAME",
                            "DIMENSION_UNIQUE_NAME", "LEVEL_UNIQUE_NAME")
        for value in member_restrictions.get(restriction, []) if value
    )
    if model_id and rowset == "MDSCHEMA_SETS":
        try:
            named_sets = await _load_model_named_sets_cached(
                model_id=model_id, tenant_slug=tenant_slug, jwt_token=jwt_token,
                project_id=project_id, persona_id=persona_id,
                deployed_version_id=deployed_version_id, freshness_key=freshness_key,
            )
        except Exception as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 401:
                raise
            if status_code == 403:
                return _model_access_fault(response)
            if status_code == 409:
                return _named_set_conflict_fault(catalog, response)
            logger.warning("Named-set catalogue unavailable: %s", exc)
            return _named_set_catalogue_unavailable_fault()
    elif model_id and (measure_members or rowset in ("MDSCHEMA_KPIS", "MDSCHEMA_MEASURES")):
        try:
            kpis_list = await _load_model_kpis_cached(
                model_id=model_id, tenant_slug=tenant_slug,
                jwt_token=jwt_token, project_id=project_id,
                persona_id=persona_id, deployed_version_id=deployed_version_id,
                freshness_key=freshness_key,
            )
        except _discovery_httpx().HTTPStatusError as exc:
            status_code = getattr(exc.response, "status_code", None)
            if status_code == 401:
                raise
            if status_code == 403:
                return _model_access_fault(exc.response)
            if status_code == 409:
                logger.error(
                    "Deployed snapshot is invalid for model %s; failing %s "
                    "rather than advertising an empty catalogue (Bug-8384): %s",
                    model_id, request_type, exc,
                )
                return _soap_fault(_deployed_snapshot_fault_message(catalog), "Server")
            logger.warning("Failed to load KPIs: %s", exc)
            return _metadata_unavailable_fault()
        except Exception as exc:
            logger.warning("Failed to load KPIs: %s", exc)
            return _metadata_unavailable_fault()

    kpi_rowsets = ("MDSCHEMA_KPIS", "MDSCHEMA_MEASURES", "MDSCHEMA_MEMBERS")
    if rowset in (*kpi_rowsets, "MDSCHEMA_SETS"):
        namespace_measures = measures if session_cube_name else real_measures
        measures = ordinary_measure_catalogue(measures, namespace_measures)
    kpi_support = {}
    if rowset in kpi_rowsets:
        kpis_list = filter_kpis_for_native_xmla(kpis_list, measures)
        kpi_support = kpi_support_catalogue(kpis_list, measures, namespace_measures)
        if rowset != "MDSCHEMA_KPIS":
            measures = measures + kpi_support_measures(
                kpis_list, {name: key for key, name in kpi_support.items()}, measures,
            )

    if session_id and rowset in ("MDSCHEMA_MEASURES", "MDSCHEMA_MEMBERS"):
        # A calculated measure created in this session is an addressable member.
        measures = measures + [
            m for m in session_calc_members.calculated_measures(
                await session_calc_members.session_members(session_id, catalog), measures,
            )
            if not is_reserved_measure_name(m["name"])
        ]
    if session_id and rowset == "MDSCHEMA_MEMBERS":
        # So is a calculated member created on a field.
        groups = session_calc_members.calculated_groups(
            await session_calc_members.session_members(session_id, catalog),
            [hierarchy_unique_name_for(d) for d in discover_dimensions],
        )
        discover_dimensions = [
            {**d, "calculated_groups": groups[hierarchy_unique_name_for(d)]}
            if hierarchy_unique_name_for(d) in groups else d
            for d in discover_dimensions
        ]

    # The query router publishes the deployed Named Queries that bind for
    # this catalogue's persona, including their output column metadata.
    if (
        model_id and deployed_version_id
        and rowset.upper() in ("DBSCHEMA_TABLES", "DBSCHEMA_COLUMNS")
    ):
        try:
            named_queries = await get_deployed_named_queries(
                model_id, jwt_token, persona_id, deployed_version_id,
            )
        except NamedQueryVisibilityUnavailable as exc:
            if exc.status_code == 409:
                return _soap_fault(
                    "The deployed model changed while reading the Named Query catalogue. Retry the request.",
                    "Server", status_code=409,
                )
            if exc.status_code == 401:
                return _downstream_authentication_fault()
            if exc.status_code == 403 and isinstance(exc.__cause__, _discovery_httpx().HTTPStatusError):
                return _model_access_fault(exc.__cause__.response)
            return _metadata_unavailable_fault()

    if request_type.upper() == "DISCOVER_XML_METADATA" and restrictions != {"ObjectExpansion": ["ReferenceOnly"]}:
        # Bug-10554: only the server description is answered (mdschema).
        return _soap_fault(
            "Tessallite answers DISCOVER_XML_METADATA only for the server, with "
            "ObjectExpansion ReferenceOnly and no other restriction.", "Client",
        )

    csdl_metadata = None
    if request_type.upper() == "DISCOVER_CSDL_METADATA" and model_id:
        try:
            table_name = await _tabular_table_name(
                model_id, tenant_slug, jwt_token, models=_all_models or None,
            )
            csdl_metadata = csdl_document(build_tabular_model(
                table_name,
                [m for m in measures if m.get("name") not in _INFO_MEASURES],
                raw_dimensions, hierarchy_defs,
            ))
        except XmlaMetadataUnavailableError:
            return _metadata_unavailable_fault()
        except Exception:
            logger.exception("Failed to build Tabular discovery metadata")
            return _metadata_unavailable_fault()

    # This large, deterministic rowset can contain thousands of member-property
    # rows. Reuse the existing bounded metadata cache after the live owner has
    # checked deployment and policy; restrictions and client profile shape it.
    rowset_key = None
    if (
        request_type.upper() == "MDSCHEMA_PROPERTIES"
        and model_id and freshness_key and session_definition is None
    ):
        shape = json.dumps(
            [catalog, restrictions, properties, endpoint_url], sort_keys=True,
            default=str,
        )
        rowset_key = _model_metadata_cache_key(
            model_id, tenant_slug, jwt_token, persona_id, deployed_version_id,
            freshness_key,
        ) + "\x00rowset-properties\x00" + hashlib.sha256(shape.encode()).hexdigest()
    cached_rowset = member_cache.get_metadata(rowset_key) if rowset_key else None
    _t_build = _time.perf_counter()
    xml_body = cached_rowset if cached_rowset is not None else build_discover_response(
        request_type=request_type,
        catalog_name=catalog,
        model_id=model_id or "",
        measures=measures,
        dimensions=discover_dimensions,
        endpoint_url=endpoint_url,
        properties=properties,
        restrictions=restrictions,
        tenant_models=tenant_models,
        member_data=member_data,
        trust_meta=trust_meta,
        hierarchy_defs=hierarchy_defs,
        named_sets=named_sets,
        kpis=kpis_list,
        named_queries=named_queries,
        cube_name=session_cube_name,
        session_cube_names=[
            session_cubes.object_name(item["definition"]["name"])
            for item in (await session_cubes.definitions(session_id, catalog)).values()
        ] if request_type.upper() == "MDSCHEMA_CUBES" and not session_cube_name else None,
        session_rows=(
            (lambda rtype, rows: session_cube_names.grouping_rows(
                rtype, rows, session_view_dimensions, private_names))
            if session_cube_name else None
        ),
        private_schema_dates=(
            await session_cubes.schema_dates(session_id, catalog)
            if request_type.upper() == "MDSCHEMA_CUBES" else None
        ),
        base_schema_date=(
            await session_cubes.base_schema_date(session_id, catalog)
            if request_type.upper() == "MDSCHEMA_CUBES" else None
        ),
        csdl_metadata=csdl_metadata,
        kpi_support=kpi_support,
    )
    if rowset_key and cached_rowset is None:
        member_cache.put_metadata(rowset_key, xml_body)
    _build_s = _time.perf_counter() - _t_build

    # Bug-9787: log every DISCOVER the way [XMLA-EXEC] logs every Execute.
    # Schema traffic was completely invisible, which is why an Excel-side save
    # failure could not be diagnosed at all -- the client asks for metadata,
    # fails, and the server log shows nothing. Row count and byte size are on
    # the line because an oversized rowset is itself a candidate cause: an
    # unrestricted MDSCHEMA_MEMBERS on this model is 82,034 rows / 74 MB / 25s.
    logger.info(
        "[XMLA-DISCOVER] type=%s restrictions=%r rows=%d bytes=%d "
        "member_fetch_s=%.2f build_s=%.2f",
        request_type,
        {k: (v[:80] if isinstance(v, str) else v)
         for k, v in (restrictions or {}).items()},
        xml_body.count("<row>"),
        len(xml_body),
        _member_fetch_s,
        _build_s,
    )

    _truncation_xml = (
        _member_truncation_messages(member_data, discover_dimensions)
        if request_type.upper() == "MDSCHEMA_MEMBERS" else ""
    )
    full_response = (
        f'<tns:DiscoverResponse>\n'
        f'  {_with_root_messages(xml_body, _truncation_xml)}\n'
        f'</tns:DiscoverResponse>'
    )

    # Log row count to confirm we're actually returning data
    row_count = full_response.count("<row>")
    # Response body not logged by default — may contain query results.
    # Summary only; set DEBUG_XMLA_RAW=1 to dump the body.
    if os.environ.get("DEBUG_XMLA_RAW") == "1":
        logger.debug(
            "xmla response: type=%s rows=%d body=%s",
            request_type,
            row_count,
            full_response[:4000],
        )
    else:
        logger.debug("xmla response: type=%s rows=%d", request_type, row_count)

    # Final pass for strict MSOLAP compatibility
    full_response = XmlaAdapter.normalize_outbound(full_response)

    return _soap_response(full_response, session_id=session_id)


# ---------------------------------------------------------------------------
# EXECUTE handler
# ---------------------------------------------------------------------------

async def _tabular_table_name(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    *,
    models: list[dict[str, Any]] | None = None,
) -> str:
    """Name of the one table a model is to Power BI: its display name (Bug-10554).

    The model description, the TMSCHEMA rowsets and every DAX answer use this
    name, so it never falls back to another spelling: an unlisted model is a
    retryable metadata fault rather than a second table name.
    """
    if models is None:
        try:
            models = await list_all_models_for_tenant(tenant_slug, jwt_token)
        except Exception as exc:
            raise XmlaMetadataUnavailableError(str(exc)) from exc
    for m in models:
        if str(m.get("id", "")) == str(model_id):
            name = str(m.get("display_name") or m.get("slug") or "").strip()
            if name:
                return name
    raise XmlaMetadataUnavailableError(f"model {model_id} is not listed for this caller")


_MULTIPLE_RESULTS_NS = "http://schemas.microsoft.com/analysisservices/2003/xmla-multipleresults"


async def _requested_join_key_metadata(
    names: set[str], *, model_id: str, model_slug: str,
    jwt_token: str, persona_id: str | None,
    deployed_version_id: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve explicitly referenced join keys on the caller’s deployment."""
    if not names or not deployed_version_id:
        return [], []

    try:
        model = _qi("postgresql", model_slug)
        statements = [
            f"SELECT {_qi('postgresql', name)} FROM {model} LIMIT 0"
            for name in sorted(names)
        ]
        fields = await bound_join_key_fields(
            model_id, statements, jwt_token, persona_id=persona_id,
            deployed_version_id=deployed_version_id,
        )
        return (
            [field for field in fields if field["kind"] == "measure"],
            [field for field in fields if field["kind"] == "dimension"],
        )
    except _discovery_httpx().HTTPError as exc:
        if isinstance(exc, _discovery_httpx().HTTPStatusError) and exc.response.status_code == 401:
            raise
        logger.warning("Could not resolve explicit join-key metadata: %s", type(exc).__name__)
    except ValueError as exc:
        logger.warning("Could not resolve explicit join-key metadata: %s", exc)
    return [], []


async def _plan_dax_with_join_keys(statement, plan, measures, dimensions, resolve_join_keys):
    """Retry with metadata the router binds for explicitly named join keys."""
    try:
        return plan(measures, dimensions)
    except ValueError:
        if resolve_join_keys is None:
            raise
        extra_measures, extra_dimensions = await resolve_join_keys(field_reference_names(statement))
        if not (extra_measures or extra_dimensions):
            raise
        return plan(measures + extra_measures, dimensions + extra_dimensions)


def _mdx_reference_heads(statement: str) -> set[tuple[str, str]]:
    try:
        return {
            (ref.node.segments[0].text, ref.node.segments[1].text)
            for ref in statement_references(statement)
            if not ref.declared and not ref.applied and _name_chain(ref.node.segments, 0, 2)
        }
    except MDXParserUnavailableError:
        # Execute's structured parser reports its own admission failure.
        return set()


def _mdx_hierarchies_for_flat_references(
    flat_dimensions: list[dict[str, Any]], dimensions: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]], hierarchy_cube_dims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Give colliding wire identities separate names inside the MDX planner."""
    if not flat_dimensions:
        return hierarchy_defs
    flat_names = {dimension["name"].casefold() for dimension in flat_dimensions}
    hierarchy_by_name = {d["name"].casefold(): d for d in hierarchy_cube_dims}
    names = {str(d.get("name") or "").casefold() for d in dimensions} | hierarchy_by_name.keys()
    result = []
    for hierarchy in hierarchy_defs:
        name = str(hierarchy.get("name") or "").strip()
        if name.casefold() not in flat_names:
            result.append(hierarchy)
            continue
        cube_hierarchy = hierarchy_by_name[name.casefold()]
        hierarchy_wire = hierarchy_unique_name_for(cube_hierarchy)
        alias = f"_xmla_hierarchy_{name}"
        while alias.casefold() in names:
            alias = "_" + alias
        names.add(alias.casefold())
        result.append({
            **hierarchy,
            "name": alias,
            "model_hierarchy_name": name,
            "display_name": hierarchy.get("display_name") or name,
            "xmla_dimension_unique_name": dimension_unique_name_for(cube_hierarchy),
            "xmla_hierarchy_unique_name": hierarchy_wire,
        })
    return result


async def _bind_session_cube(
    definition: SessionCubeStatement, measures: list[dict[str, Any]],
    cube_dimensions: list[dict[str, Any]], *,
    namespace_measures: list[dict[str, Any]],
    model_id: str, model_slug: str, jwt_token: str,
    persona_id: str | None, deployed_version_id: str | None,
) -> tuple[session_cubes.BoundSessionCube, list[dict[str, Any]]]:
    """Rebind the private definition against the caller's current model."""
    measures = ordinary_measure_catalogue(measures, namespace_measures)
    explicit_measures, explicit_dimensions = await _requested_join_key_metadata(
        session_cubes.missing_source_field_names(definition, measures, cube_dimensions),
        model_id=model_id, model_slug=model_slug, jwt_token=jwt_token,
        persona_id=persona_id, deployed_version_id=deployed_version_id,
    )
    view = session_cubes.bind_definition(
        definition, measures + ordinary_measure_catalogue(explicit_measures, namespace_measures),
        cube_dimensions + build_cube_dimensions(explicit_dimensions, []),
    )
    return view, explicit_dimensions


class DeployedModelRequest(BaseModel):
    model_id: uuid.UUID
    project_id: uuid.UUID
    deployed_version_id: uuid.UUID
    persona_id: str | None = None
    fact_group_id: str | None = None
    model_personas: dict[str, str] = Field(default_factory=dict)
    model_fact_groups: dict[str, str] = Field(default_factory=dict)


class ReportSetRequest(DeployedModelRequest):
    name: str = Field(min_length=1)


class WorksheetMembersRequest(DeployedModelRequest):
    dimension: str = Field(min_length=1)
    list_type: Literal["number", "string"]
    # None is the SQL NULL member, which a SQL list selects with IS NULL.
    values: list[str | None]


def _worksheet_source_value(value: str | None, kind: str, list_type: str) -> Any:
    """Restore one SQL list member as a source value of the selected attribute.

    A numeric SQL literal compares by exact value, so 7.0 selects integer 7,
    while the integer decoder accepts only integer spellings. Give it the
    exact integral spelling; refuse a fraction rather than round it.
    """
    from sys import get_int_max_str_digits
    from shared.typed_member_ref import UnsupportedMemberKeyType, decode_member_source_value

    try:
        return decode_member_source_value(value, kind)
    except UnsupportedMemberKeyType:
        if list_type != "number":
            raise
    number = Decimal(value)
    digit_limit = get_int_max_str_digits()
    if (not number.is_finite() or number != number.to_integral_value()
            or (digit_limit and number.adjusted() >= digit_limit)):
        raise ValueError("Not an exact integer member")
    return decode_member_source_value(str(int(number)), kind)


def _worksheet_members(body: WorksheetMembersRequest, dimensions: list, hierarchies: list) -> dict:
    from shared.type_family import is_datetime
    from shared.typed_member_ref import UnsupportedMemberKeyType
    from src.dax.cube_model import ORIGIN_ATTRIBUTE

    fields = [
        field for field in build_cube_dimensions(dimensions, hierarchies)
        if field["name"] == body.dimension and field["hierarchy_origin"] == ORIGIN_ATTRIBUTE
    ]
    if len(fields) != 1 or not fields[0].get("data_type"):
        raise HTTPException(422, "A published attribute with a declared type is required.")
    field = fields[0]
    kind = field["data_type"]
    wire = hierarchy_unique_name_for(field)
    refs = []
    try:
        for value in body.values:
            # Both authored SQL literals and serialized JSONB query cells
            # already carry the input spelling for the selected attribute.
            key = _worksheet_source_value(value, kind, body.list_type)
            if key is not None and kind.strip().casefold() == "jsonb" and body.list_type == "number":
                if isinstance(key, bool) or not isinstance(key, (int, Decimal)):
                    raise ValueError("Invalid numeric member")
            if isinstance(key, Decimal) and not key.is_finite():
                raise ValueError("Non-finite member")
            if isinstance(key, float) and Decimal(str(key)) != Decimal(value):
                raise ValueError("Inexact member")
            if is_datetime(kind) and isinstance(key, str):
                raise ValueError("Invalid temporal member")
            refs.append(canonical_member_uname(wire, body.dimension, [key], is_multi_level=False))
    except (UnsupportedMemberKeyType, ValueError, ArithmeticError) as exc:
        raise HTTPException(422, "A list value cannot identify a member of this dimension.") from exc
    return {"member_refs": refs}


def _zone_member_value(key: Any, kind: str | None) -> str | bool:
    """Keep Boolean predicates native and exact numeric spellings out of JS Number."""
    from shared.type_family import is_boolean
    from shared.result_members import member_caption
    from shared.typed_member_ref import (
        UnsupportedMemberKeyType, decode_member_source_value, serialize_jsonb_value,
    )
    from src.dax.member_uname import member_key_identity

    try:
        if (kind or "").casefold() == "jsonb":
            value = serialize_jsonb_value(key)
        elif isinstance(key, bool):
            if is_boolean(kind):
                return key
            raise ValueError("Boolean key requires a Boolean dimension")
        elif isinstance(key, (Decimal, float)):
            value = format(Decimal(str(key)), "f")
        else:
            value = key if isinstance(key, str) else member_caption(key)
        restored = decode_member_source_value(value, kind)
        if key is not None and member_key_identity(restored) == member_key_identity(key):
            return value
    except (UnsupportedMemberKeyType, ValueError, ArithmeticError):
        pass
    raise HTTPException(422, "The zone filter cannot represent this member identity exactly.")


# Report-set refusals carry fixed texts: the model service shows them to the
# Excel user, so they never include fault text, expressions or field names.
REPORT_SET_INCOMPLETE = "The complete list membership could not be retrieved."
REPORT_SET_FAILED = "The list could not be evaluated."
REPORT_SET_DENIED = "Access to this list is denied."
REPORT_SET_UNAVAILABLE = "Model metadata is temporarily unavailable. Retry the request."
REPORT_SET_NOT_ONE_DIMENSION = "A zone requires one flat dimension."


# Nested Execute tasks inherit the same signal. A denied contributing read
# invalidates the entire membership, even if its rows are empty or discarded.
_report_set_denied: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "report_set_denied", default=None,
)


def _raise_report_access_error(status: int, exc: Exception) -> None:
    if status == 401:
        raise HTTPException(401, "Authentication required.") from exc
    if status == 403:
        raise HTTPException(403, REPORT_SET_DENIED) from exc


async def _evaluate_report_set(evaluate, name: str) -> list[str]:
    """Run the published set through governed Execute and classify its faults.

    Evaluation failing says nothing about the set's shape: an access denial,
    an incomplete result and any other fault each keep their own refusal.
    """
    try:
        return await evaluate(f"[{_escape_mdx_bracket_name(name)}]", False)
    except _NestedExecuteFault as exc:
        _raise_report_access_error(exc.response.status_code, exc)
        if exc.response.status_code == 200 and "Retry-After" in exc.response.headers:
            raise HTTPException(503, REPORT_SET_UNAVAILABLE) from exc
        if str(exc) == REPORT_SET_INCOMPLETE:
            raise HTTPException(status_code=422, detail=REPORT_SET_INCOMPLETE) from exc
        logger.info("Report-set evaluation failed: %s", exc)
        raise HTTPException(status_code=502, detail=REPORT_SET_FAILED) from exc
    except ValueError as exc:
        logger.info("Report-set evaluation failed: %s", exc)
        raise HTTPException(status_code=502, detail=REPORT_SET_FAILED) from exc


def _report_set_zone_items(
    members: list[str], dimensions: list, hierarchies: list, types: dict[str, str | None],
) -> dict:
    """Bind evaluated members to one flat dimension, or refuse the zone."""
    from shared.result_members import member_caption
    from src.dax.member_uname import parse_member_uname

    flat, paths = _member_level_maps(dimensions, hierarchies)
    dimension = None
    items = []
    for ordinal, member in enumerate(members, 1):
        try:
            hierarchy, level, grammar, keys = parse_member_uname(member)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=REPORT_SET_NOT_ONE_DIMENSION) from exc
        address = hierarchy.casefold()
        name = paths[address][1][0] if address in flat else None
        if (name is None or grammar not in {"key", "caption"} or len(keys) != 1
                or dimension not in (None, name)
                or (level and level.casefold() not in flat[address])):
            raise HTTPException(status_code=422, detail=REPORT_SET_NOT_ONE_DIMENSION)
        dimension = name
        key = _zone_member_value(keys[0], types.get(name))
        items.append({"ordinal": ordinal, "key": key, "caption": member_caption(keys[0])})
    return {"items": items, "total_count": len(items), "bind_dimension": dimension}


@router.post("/report-set/members", include_in_schema=False)
async def report_set_members(
    body: ReportSetRequest | WorksheetMembersRequest,
    credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer()),
) -> dict:
    """Render worksheet keys or resolve a published set through XMLA Execute."""
    bearer = credentials.credentials
    tenant = _tenant_from_jwt(bearer)
    if not tenant:
        raise HTTPException(status_code=401, detail="Invalid bearer")
    model = str(body.model_id)
    personas = dict(body.model_personas)
    if body.persona_id and personas.setdefault(model, body.persona_id) != body.persona_id:
        raise HTTPException(status_code=400, detail="Conflicting persona")
    scope = xmla_query_scope.set({
        "model_id": model, "model_personas": personas,
        "fact_group_id": body.fact_group_id, "model_fact_groups": body.model_fact_groups,
        "deployed_versions": {model: str(body.deployed_version_id)},
    })
    admission = admitted_query_bearer.set(None)
    try:
        await check_gateway_query_ingress(tenant)
        admitted_query_bearer.set(bearer)
        _, dimensions, hierarchies = await _load_model_metadata_cached(
            model_id=model, project_id=str(body.project_id), tenant_slug=tenant,
            jwt_token=bearer, persona_id=personas.get(model),
            deployed_version_id=str(body.deployed_version_id),
        )
        if isinstance(body, WorksheetMembersRequest):
            return _worksheet_members(body, dimensions, hierarchies)
        types = _dim_type_map_from_meta(dimensions)
        method = ET.fromstring(
            "<Execute><Command><Statement/></Command><Properties>"
            "<PropertyList><Catalog/></PropertyList></Properties></Execute>"
        )
        method.find(".//Catalog").text = model
        evaluate = _governed_set_evaluator(
            method, f"SELECT {{}} ON 0 FROM [{model}]", tenant, bearer,
            incomplete_result_message=REPORT_SET_INCOMPLETE,
        )
        token = _report_set_denied.set(asyncio.Event())
        try:
            members = await _evaluate_report_set(evaluate, body.name)
        finally:
            _report_set_denied.reset(token)
        return _report_set_zone_items(members, dimensions, hierarchies, types)
    except _discovery_httpx().HTTPStatusError as exc:
        _raise_report_access_error(exc.response.status_code, exc)
        raise HTTPException(503, REPORT_SET_UNAVAILABLE) from exc
    except (XmlaMetadataUnavailableError, _discovery_httpx().RequestError) as exc:
        raise HTTPException(503, REPORT_SET_UNAVAILABLE) from exc
    except GatewayQueryRateLimitExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except GatewayQueryAdmissionUnavailable as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    finally:
        admitted_query_bearer.reset(admission)
        xmla_query_scope.reset(scope)


class SavedDaxBindingRequest(DeployedModelRequest):
    statements: list[str] = Field(min_length=1, max_length=100)


@router.post("/saved-dax/bind", include_in_schema=False)
async def bind_saved_dax(
    body: SavedDaxBindingRequest,
    credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer()),
) -> list[str | None]:
    """Return the comment-free text only for plans the recipient can bind."""
    import httpx

    from src.router_client import bind_query_statements, list_models_for_project

    jwt_token = credentials.credentials
    tenant_id = _tenant_from_jwt(jwt_token)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Invalid bearer")
    model_id, project_id, version_id = map(str, (body.model_id, body.project_id, body.deployed_version_id))
    scope = xmla_query_scope.set({
        "model_id": model_id,
        "fact_group_id": body.fact_group_id,
        "model_personas": body.model_personas,
        "model_fact_groups": body.model_fact_groups,
        "deployed_versions": {model_id: version_id},
    })
    try:
        models = await list_models_for_project(project_id, tenant_id, jwt_token)
        model = next((m for m in models if str(m["id"]) == model_id), None)
        if model is None or model.get("deployed_version_id") != version_id:
            raise HTTPException(status_code=404, detail="Deployed model unavailable")
        table_name = await _tabular_table_name(model_id, tenant_id, jwt_token, models=models)
        measures, dimensions, hierarchies = await _load_model_metadata_cached(
            model_id=model_id, project_id=project_id, tenant_slug=tenant_id, jwt_token=jwt_token,
            persona_id=body.persona_id, deployed_version_id=version_id,
        )
        surface = await get_model_field_surface(
            model_id, jwt_token, persona_id=body.persona_id, deployed_version_id=version_id,
        )
        dimension_ids = {str(dimension.get("id")) for dimension in dimensions}
        dimensions += [
            dimension for dimension in dimensions_from_field_surface([], surface)
            if str(dimension["id"]) not in dimension_ids
        ]
        known_names = {str(field.get("name") or "").casefold() for field in (*measures, *dimensions)}

        async def resolve_join_keys(names: set[str]):
            return await _requested_join_key_metadata(
                names - known_names, model_id=model_id, model_slug=model["slug"],
                jwt_token=jwt_token, persona_id=body.persona_id, deployed_version_id=version_id,
            )

        results = []
        for statement in body.statements:
            try:
                dax = comment_free_dax(statement)

                def plan(measures_meta, dimensions_meta):
                    return plan_dax_bindings(
                        dax, table_name=table_name, measures_meta=measures_meta, dimensions_meta=dimensions_meta,
                        hierarchy_meta=hierarchies, model_slug=model["slug"],
                    )

                probes = await _plan_dax_with_join_keys(
                    dax, plan, measures, dimensions, resolve_join_keys,
                )
                binds = not probes or await bind_query_statements(
                    model_id, probes, jwt_token, persona_id=body.persona_id,
                    deployed_version_id=version_id, saved_item=True,
                )
            except ValueError:
                binds = False
            results.append(dax if binds else None)
        return results
    except (httpx.HTTPError, XmlaMetadataUnavailableError):
        raise HTTPException(status_code=503, detail="Saved DAX binding unavailable") from None
    finally:
        xmla_query_scope.reset(scope)


async def _dax_answer(
    statement: str,
    *,
    execute_query_fn,
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    persona_id: str | None,
    include_hidden: bool,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
    model_slug: str,
    session_id: str,
    source_text_order: bool = False,
    resolve_join_keys: Callable[
        [set[str]], Awaitable[tuple[list[dict[str, Any]], list[dict[str, Any]]]]
    ] | None = None,
) -> Response:
    """Answer a DAX request with one tabular rowset per EVALUATE (Bug-10554).

    ``source_text_order``: the statements reach the model's source unchanged,
    so the router may be asked whether that source orders text as a DAX
    answer does (Bug-13175). A grouping view rewrites them; it is never asked.

    ``plan_dax_batch`` turns the statement into plain SQL over the persona model;
    each statement is run by the query router through *execute_query_fn*, the
    Execute's one governed funnel, with the caller's persona. A refusal of the
    plan or of any statement fails the whole query; a truncated result is a
    refusal too, since a partial answer would carry wrong totals.
    """
    async def run(sql: str) -> list[dict[str, Any]]:
        empty_columns: set[str] = set()
        while True:
            try:
                result = await execute_query_fn(
                    model_id=model_id, sql=sql, tenant_slug=tenant_slug,
                    jwt_token=jwt_token, protocol="jdbc", include_hidden=include_hidden,
                    persona_id=persona_id,
                )
                break
            except QueryRouterError as exc:
                if not exc.undefined_above_comparison_level:
                    raise
                # The router has already bound and secured these measures.
                # Map only its typed empty-cell outcome, as the MDX path does.
                # Omit its whole projection: COUNT(NULL) would be zero, and
                # a SQL NULL constant can force other period measures onto
                # the model's row-expression path. The tabular result keeps
                # the declared column and its authoritative empty value.
                from sqlglot import exp, parse_one

                tree = parse_one(sql, read="postgres")
                if not isinstance(tree, exp.Select):
                    raise
                undefined = {name.casefold() for name in exc.undefined_grain_measures}
                changed = False
                for projection in list(tree.expressions):
                    if not any(c.name.casefold() in undefined
                               for c in projection.find_all(exp.Column)):
                        continue
                    empty_columns.add(projection.alias_or_name)
                    projection.pop()
                    changed = True
                if not changed:
                    raise
                if not tree.expressions:
                    if any(c.name.casefold() in undefined for c in tree.find_all(exp.Column)):
                        raise
                    # A scalar statement asking only for undefined measures
                    # already has its complete answer from the router.
                    result = {"rows": [{}]}
                    break
                # Each retry removes affected projections. Filters, grouping,
                # other measures and the governed caller context stay intact.
                sql = tree.sql(dialect="postgres")
        if result.get("truncated"):
            raise ValueError(
                "The answer has more rows than this server returns for one query; "
                "filter or summarise the visual."
            )
        return [{**row, **{name: None for name in empty_columns}}
                for row in result.get("rows") or []]

    async def text_order(sql: str, fields: list[str]) -> bool:
        return await source_orders_text_ignoring_case(
            model_id, sql, fields, jwt_token, persona_id=persona_id,
        )

    try:
        table_name = await _tabular_table_name(model_id, tenant_slug, jwt_token)

        def plan(measures, dimensions):
            return plan_dax_batch(
                statement, table_name=table_name, measures_meta=measures,
                dimensions_meta=dimensions, hierarchy_meta=hierarchy_defs,
                model_slug=model_slug, text_order=text_order if source_text_order else None,
            )

        queries = await _plan_dax_with_join_keys(
            statement, plan, measures_meta, dimensions_meta, resolve_join_keys,
        )
        answers = [dax_rowset(query.columns(), await query.answer(run)) for query in queries]
    except XmlaMetadataUnavailableError:
        return _metadata_unavailable_fault()
    except (ValueError, QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
        logger.warning("DAX query refused: %s | stmt=%r", exc, statement[:2000])
        return _soap_fault(str(exc), "Client")
    except QueryRouterError as exc:
        return _router_error_fault(exc)
    if len(answers) > 1:
        # Several EVALUATEs (query batching): one root per statement in a
        # results element, as Analysis Services answers a batch.
        roots = "".join(a.removeprefix("<return>").removesuffix("</return>") for a in answers)
        answers = [f'<return><results xmlns="{_MULTIPLE_RESULTS_NS}">{roots}</results></return>']
    return _soap_response(
        f'<tns:ExecuteResponse>{answers[0]}</tns:ExecuteResponse>',
        session_id=session_id,
    )


async def _handle_tmschema_dmv(
    statement: str,
    catalog: str,
    tenant_slug: str,
    jwt_token: str,
    session_id: str,
) -> Response:
    """Answer a ``$SYSTEM.TMSCHEMA_*`` DMV Execute from model metadata (Bug-5430).

    Power BI / "Analyze in Excel" read the Tabular metadata surface via these
    DMVs. We resolve the catalog's model, fetch its measures / dimensions /
    hierarchies, and project the requested TMSCHEMA table as a flat XMLA Rowset
    (the same response shape DRILLTHROUGH uses). An unresolved catalog or an
    unknown TMSCHEMA table yields a conformant empty rowset rather than a fault,
    so the discovery sequence proceeds.
    """
    from src.dax.mdschema import _build_rowset_xml

    table = _tmschema_table_name(statement)
    measures: list[dict[str, Any]] = []
    dimensions: list[dict[str, Any]] = []
    hierarchy_defs: list[dict[str, Any]] = []

    try:
        model_id, project_id, persona, _dmv_dvid, freshness_key, _ = await _resolve_fresh_model(
            catalog, tenant_slug, jwt_token,
        )
        if catalog and not model_id:
            return _unknown_catalog_fault(catalog, tenant_slug)
    except AmbiguousCatalogError as exc:
        # Bug-9825: refuse rather than pick. Serving one of several models
        # that share a slug is how a workbook silently binds to the wrong
        # project. The fault names the collision so the user can reconnect
        # using the qualified identity from the catalog list.
        logger.warning("Ambiguous catalog %r: %s", exc.catalog, exc.matches)
        return _soap_fault(str(exc))
    except XmlaMetadataUnavailableError:
        return _metadata_unavailable_fault()
    except _discovery_httpx().HTTPStatusError as exc:
        return _xmla_request_error(exc)
    # Bug-6628: thread persona_id into metadata fetches.
    _dmv_persona_id = str(persona["id"]) if persona and persona.get("id") else None
    is_technical_view = _persona_includes_hidden(persona)
    if model_id:
        # Required metadata is all-or-fault so the DMV cannot advertise a
        # silently incomplete model. Bug-10602: same business-view rule as
        # Discover.
        metadata, surface, _ = await _load_bound_model_metadata(
            model_id=model_id, project_id=project_id,
            tenant_slug=tenant_slug, jwt_token=jwt_token,
            persona_id=_dmv_persona_id, deployed_version_id=_dmv_dvid,
            freshness_key=freshness_key,
            include_measure_expressions=table == "TMSCHEMA_MEASURES",
        )
        if isinstance(metadata, XmlaMetadataUnavailableError):
            return _metadata_unavailable_fault()
        if isinstance(metadata, BaseException):
            return _xmla_request_error(metadata)
        if isinstance(surface, BaseException):
            logger.warning("Governed DMV field surface unavailable: %s", surface)
            return _metadata_unavailable_fault()
        measures, dimensions, hierarchy_defs = metadata
        measures, dimensions, hierarchy_defs = _catalogue_metadata_from_field_surface(
            measures, dimensions, hierarchy_defs, surface,
        )

    if is_technical_view:
        def _unhide(item: dict[str, Any]) -> dict[str, Any]:
            return {**item, "is_hidden": False}

        dimensions = [_unhide(d) for d in dimensions]

    if model_id:
        try:
            table_name = await _tabular_table_name(model_id, tenant_slug, jwt_token)
        except XmlaMetadataUnavailableError:
            return _metadata_unavailable_fault()
    else:
        table_name = catalog or "Model"
    try:
        col_defs, rows = tmschema_rowset(
            build_tabular_model(table_name, measures, dimensions, hierarchy_defs), table,
        )
    except Exception:
        logger.exception("Failed to build Tabular DMV metadata")
        return _metadata_unavailable_fault()
    xml_body = _build_rowset_xml(col_defs, rows)
    return _soap_response(
        f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
        session_id=session_id,
    )


async def _handle_schema_dmv(
    method_el: ET.Element,
    query: schema_dmv.DmvQuery,
    catalog: str,
    tenant_slug: str,
    jwt_token: str,
    session_id: str,
) -> Response:
    """Answer ``SELECT ... FROM $SYSTEM.<schema rowset>`` with that rowset's Discover (Bug-10554)."""
    try:
        params = _parse_xmla_parameters(method_el)
        discover = schema_dmv.discover_element(query, catalog, params)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    with _internal_soap_response():
        response = await _handle_discover(discover, tenant_slug, jwt_token, "", session_id)
    try:
        xml_body = schema_dmv.answer(query, params, response.body)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    if xml_body is None:
        return response
    return _soap_response(
        f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
        session_id=session_id,
    )



# Bug-8717: normalize accepted Measures namespace spellings from parsed references.
_MEASURES_NS_PROPERTIES = frozenset({
    "members", "allmembers", "currentmember", "children", "defaultmember",
    "name", "uniquename", "caption", "level", "levels", "dimension",
    "hierarchy", "count", "item", "parent", "firstchild", "lastchild",
    "siblings", "prevmember", "nextmember", "lag", "lead", "value",
    "properties", "ordinal", "membervalue",
})


def _canonical_measures_namespace(statement: str) -> str:
    """Rewrite unbracketed Measures references to ``[Measures].[Name]`` (Bug-8717).

    Only real syntax is rewritten: a match starting inside a [bracketed name]
    or a double-quoted literal is left alone, and member properties such as
    ``[Measures].Members`` are not measure names.
    """
    try:
        parsed = parse_mdx_statement(statement)
    except MDXParserUnavailableError:
        # This pre-admission normalization has no fallback parser. Leave the
        # source intact so the Execute admission gate can return its existing
        # structured-parser-unavailable client fault.
        return statement
    if not parsed.has_error:
        references = statement_references(statement, include_strto_bodies=False)
    else:
        expression = parse_mdx_expression(statement)
        if expression.has_error:
            return statement
        references = tuple(expression_references(
            statement, include_strto_bodies=False,
        ))

    replacements: list[tuple[int, int, str]] = []
    for reference in references:
        segments = reference.node.segments
        if len(segments) < 2:
            continue
        namespace, name = segments[:2]
        if (
            namespace.kind not in {"name", "ident"}
            or namespace.text.casefold() != "measures"
            or name.kind not in {"name", "ident"}
            or not name.dotted
            or reference.applied
        ):
            continue
        if namespace.kind == "name" and name.kind == "name":
            continue
        if name.kind == "ident" and name.text.casefold() in _MEASURES_NS_PROPERTIES:
            continue
        if namespace.start < 0 or name.end <= namespace.start:
            continue
        source_name = statement[name.start:name.end]
        if name.kind == "ident":
            source_name = f"[{source_name}]"
        replacements.append((namespace.start, name.end, f"[Measures].{source_name}"))

    for start, end, replacement in sorted(replacements, reverse=True):
        statement = statement[:start] + replacement + statement[end:]
    return statement


def _strip_leading_mdx_comments(text: str) -> str:
    """Compatibility adapter for parser-owned comment normalization."""
    return _mdx_strip_literals_and_comments(
        text or "", comments_only=True,
    ).lstrip()




_MDX_UNPARSEABLE = (
    "The MDX statement could not be parsed by the structured MDX parser "
    "(syntax error or unsupported construct) and was refused. It was not "
    "interpreted by a fallback translator."
)


def _parse_mdx_for_execute(statement: str) -> ParsedMDX:
    """Parse MDX for Execute — the structured parser is the ADMISSION AUTHORITY.

    Wave C #3: the gateway FAILS CLOSED (raises ``ValueError`` → SOAP client fault)
    when, for ANY MDX statement class (normal SELECT, WITH MEMBER/SET, DRILLTHROUGH):

      * the structured MDX parser dependency is UNAVAILABLE — no structured proof
        the statement is well-formed; or
      * the structured parse reports a syntax/ERROR/MISSING node (``has_error``) —
        a malformed statement, or a construct outside the grammar's supported set.

    The regex/SQL translator runs ONLY after a clean structured parse: a malformed
    MDX statement can never reach execution via a fallback interpretation.

    The MDX grammar was fixed (Wave C, Bug-9443) so ``has_error`` is a RELIABLE
    signal: comments, ``Filter``/``Left``/``CurrentMember`` predicates, subselect
    FROM-clauses, and ``Generate``/``Ascendants`` inside WITH MEMBER/SET now parse
    cleanly, so the gate no longer rejects valid Excel/Power BI queries.

    Exemptions:
      * DAX (``EVALUATE`` / ``DEFINE``) is not MDX — the MDX grammar cannot parse
        it, so its ``has_error`` is meaningless here. The DAX translator
        (``dax_plan.plan_dax_batch``) is its authority and raises its
        own client faults; DAX is admitted past the has_error gate.
      * Genuine non-MDX surfaces (empty connection handshakes, supported
        ``$SYSTEM.TMSCHEMA_*`` DMVs) are intercepted by the caller BEFORE this gate.
    """
    try:
        parsed = parse_mdx_statement(statement)
    except MDXParserUnavailableError as exc:
        raise ValueError(_MDX_PARSER_UNAVAILABLE) from exc

    if _is_dax_statement(statement):
        # DAX, not MDX — admit past the MDX has_error gate; the DAX translator is
        # the authority and raises its own client faults. Leading comments are
        # stripped first so ``// x\nEVALUATE ...`` is still recognised as DAX
        # (WC3-U2).
        return parsed
    if parsed.has_error:
        raise ValueError(_MDX_UNPARSEABLE)
    return parsed


@dataclass
class _RankCandidateRead:
    axis: int
    count: int | None = None


_ranked_parent_budget: contextvars.ContextVar[RankedParentBudget] = contextvars.ContextVar(
    "xmla_ranked_parent_budget",
)


class _IncompleteExecuteResult(ValueError):
    """A governed read cannot supply the full result from the required deployment."""


async def _handle_execute(
    method_el: ET.Element,
    tenant_slug: str,
    jwt_token: str,
    session_id: str = "",
    *,
    member_bounds: MemberBoundsAnswer | None = None,
    nested: bool = False,
    resolve_axis_selections: bool = False,
    member_domain_probe: bool = False,
    calculation_context: str | None = None,
    defer_non_empty: bool = False,
    incomplete_result_message: str | None = None,
    rank_candidates: _RankCandidateRead | None = None,
) -> Response:
    """Run one XMLA Execute; a same-session <Cancel> stops all of its work.

    ``nested`` marks a statement this gateway wrote itself to evaluate part of
    a client statement (a set, a "has data" test, a member list). The measures
    in it are operands of that evaluation, not measures the user placed on a
    report, so one with no value at its grain is a cell without a value there
    and never fails the client's statement.

    ``member_bounds`` is for this gateway's own member requests (Bug-10941):
    the statement is carried through the whole Execute path as usual, and its
    query asks for the first and last member value in place of the list. The
    two values are left in ``member_bounds``; the response carries no data.

    The body registers the request task under ``session_id`` before query-capable
    statement expansion. A client <Cancel> then cancels it wherever it
    is waiting, including saved-set membership and subtotal / member re-queries
    query. This wrapper turns that cancellation into a fault and releases the
    registration; any other cancellation propagates unchanged.
    """
    task = asyncio.current_task()
    rank_budget_token = (
        _ranked_parent_budget.set(RankedParentBudget(lambda: system_snapshot_get("gateway.xmla_ranked_parent_limit")))
        if not nested or _ranked_parent_budget.get(None) is None else None
    )
    admission = None if nested else admitted_query_bearer.set(None)
    listing_token = _listing_is_hint.set(True)
    view_names_token = _session_view_names.set(None)
    address_token = _ordinary_measure_addresses.set({})
    scope_token = xmla_query_scope.set(xmla_query_scope.get())
    verified_token = (
        None if nested and _verified_member_selections.get() is not None
        else _verified_member_selections.set({})
    )
    try:
        with statement_parse_scope():
            response = await _handle_execute_body(
                method_el, tenant_slug, jwt_token, session_id,
                member_bounds=member_bounds, nested=nested, calculation_context=calculation_context,
                resolve_axis_selections=resolve_axis_selections,
                member_domain_probe=member_domain_probe,
                defer_non_empty=defer_non_empty,
                incomplete_result_message=incomplete_result_message, rank_candidates=rank_candidates,
            )
        denied = _report_set_denied.get()
        if denied is not None and denied.is_set():
            return _soap_fault(REPORT_SET_DENIED, "Client", 403)
        return response
    except _TrustMetadataUnavailable:
        return _trust_metadata_unavailable_fault()
    except asyncio.CancelledError:
        # A nested, sessionless Execute (set evaluation) lets the cancellation
        # reach the outer request, which answers it.
        if not (session_id and not nested and _consume_client_cancel()):
            raise
        logger.info(
            "XMLA Execute cancelled by client Cancel request (session=%r)",
            session_id,
        )
        return _soap_fault("Query cancelled by client request.", "Client")
    finally:
        if admission is not None:
            admitted_query_bearer.reset(admission)
        xmla_query_scope.reset(scope_token)
        _listing_is_hint.reset(listing_token)
        _session_view_names.reset(view_names_token)
        _ordinary_measure_addresses.reset(address_token)
        if rank_budget_token is not None:
            _ranked_parent_budget.reset(rank_budget_token)
        if verified_token is not None:
            _verified_member_selections.reset(verified_token)
        if session_id and task is not None and not nested:
            async with _xmla_inflight_lock:
                if _xmla_inflight_tasks.get(session_id) is task:
                    _xmla_inflight_tasks.pop(session_id, None)
            _xmla_client_cancelled.discard(task)




async def _execute_deployed_query(
    deployed_version_id: str | None, *, member_result: bool, **kwargs,
) -> dict[str, Any]:
    if member_result and kwargs.get("caption_dimensions") is None:
        kwargs["caption_dimensions"] = []
    result = await execute_query(**kwargs)
    denied = _report_set_denied.get()
    if denied is not None and execute_response_denied_all(result):
        denied.set()
    executed_version = result.get("executed_deployed_version_id")
    if deployed_version_id and executed_version and executed_version != deployed_version_id:
        raise _IncompleteExecuteResult("The query result does not match the requested model deployment.")
    return result


async def _handle_execute_body(
    method_el: ET.Element,
    tenant_slug: str,
    jwt_token: str,
    session_id: str = "",
    *,
    member_bounds: MemberBoundsAnswer | None = None,
    nested: bool = False,
    resolve_axis_selections: bool = False,
    member_domain_probe: bool = False,
    calculation_context: str | None = None,
    defer_non_empty: bool = False,
    incomplete_result_message: str | None = None,
    rank_candidates: _RankCandidateRead | None = None,
) -> Response:
    # Bug-5888 (fixes Bug-5436b's false-success gap): an XMLA Execute whose
    # Command is <Cancel> asks the server to abort an in-flight command on a
    # connection/session/SPID. Tessallite does not hold a server-side cursor,
    # but the in-flight query-router call for that session IS a real
    # cancellable asyncio task (registered in `_xmla_inflight_tasks` by the
    # Execute path below). Cancel now actually cancels it when one exists,
    # instead of unconditionally claiming success. This must run BEFORE
    # statement extraction: a Cancel command carries no <Statement>, so it
    # would otherwise fall into the empty-handshake path and (harmlessly but
    # incorrectly) be treated as a connection probe.
    if _is_cancel_command(method_el):
        cancelled = False
        async with _xmla_inflight_lock:
            task = _xmla_inflight_tasks.get(session_id) if session_id else None
        if task is not None and not task.done():
            _xmla_client_cancelled.add(task)
            task.cancel()
            cancelled = True
        logger.info(
            "xmla cancel command (session=%r): %s",
            session_id,
            "cancelled in-flight query" if cancelled else "no matching in-flight query",
        )
        return _soap_response(
            '<tns:ExecuteResponse>'
            '<return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return>'
            '</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Extract the DAX statement first — MSOLAP sends an empty Execute as a
    # connection handshake before any catalog is selected. Return an empty
    # success response so MSOLAP treats the connection as established.
    dax_statement = _find_command_statement(method_el)
    # Bug-8720 / Bug-8718 / Bug-5707: comments carry no meaning, but the
    # statement is read by many text scanners after this point (measure,
    # KPI-goal and named-set detection). A name mentioned only in a comment was
    # treated as requested. Blank every comment ONCE here (same length; names
    # and strings untouched) so no downstream reader can see one.
    if dax_statement:
        dax_statement = _mdx_strip_literals_and_comments(
            dax_statement, comments_only=True,
        )
        if not nested:
            # First, because every other reader takes a second or more for a
            # filter of many thousand members (Bug-19502).
            try:
                require_mdx_filter_member_limit(dax_statement)
            except MDXParserUnavailableError:
                pass  # The statement checks below own that answer.
            except ValueError as exc:
                return _soap_fault(str(exc), "Client")
        # Bug-8717: one canonical [Measures].[Name] spelling for every reader.
        dax_statement = _canonical_measures_namespace(dax_statement)
    # Treat MDX empty-set expressions as a connection handshake — MSOLAP
    # sends "{}" or "{ }" as a schema probe before issuing real queries.
    if dax_statement and dax_statement.strip().strip("{}").strip() == "":
        dax_statement = None
    if not dax_statement:
        # MSOLAP sends an empty Execute as a connection handshake.
        return _soap_response(
            '<tns:ExecuteResponse>'
            '<return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return>'
            '</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Register the whole outer Execute before set expansion can issue its first
    # router query. Nested evaluations keep their outer request's ownership;
    # _handle_execute releases this registration on every exit path.
    cancel_key = (session_id or None) if not nested else None
    if cancel_key:
        request_task = asyncio.current_task()
        async with _xmla_inflight_lock:
            if request_task is not None:
                _xmla_inflight_tasks[cancel_key] = request_task

    properties = _parse_properties(method_el)
    catalog = properties.get("Catalog", "")

    # Bug-9766: ``REFRESH CUBE [<cube>]`` is DDL, not a SELECT the MDX parser
    # accepts — intercept before it reaches that gate (see _is_refresh_cube_statement)
    # and acknowledge success. No catalog/model resolution needed: there is no
    # server-side cube cache here to look up or invalidate.
    if _is_refresh_cube_statement(dax_statement):
        return _soap_response(
            '<tns:ExecuteResponse>'
            '<return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return>'
            '</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Bug-11501: Excel drops its private view before it creates the next one,
    # and abandons the Group when the DROP is refused. The view is session
    # state only, so dropping it needs no model resolution.
    try:
        dropped_cube = parse_session_cube_drop(dax_statement)
    except MDXParserUnavailableError as exc:
        return _xmla_request_error(exc)
    if dropped_cube is not None:
        if not await session_cubes.forget(session_id, catalog, dropped_cube):
            return _soap_fault(
                f"The session cube {dropped_cube} does not exist in this session.", "Client",
            )
        logger.info("[XMLA-EXEC] stmt=%r -> session cube dropped (session=%r)",
                    dax_statement, session_id)
        return _soap_response(
            '<tns:ExecuteResponse><return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return></tns:ExecuteResponse>', session_id=session_id,
        )

    # Bind CREATE on the same current persona surface as SELECT below. State
    # contains only the definition; it is rebound before every subsequent use.
    session_cube_ddl = None
    if _SESSION_CUBE_DDL.match(dax_statement):
        try:
            session_cube_ddl = parse_session_cube_statement(dax_statement)
        except MDXParserUnavailableError as exc:
            return _xmla_request_error(exc)
        if session_cube_ddl is None:
            return _soap_fault("The session-cube definition is incomplete or unsupported.", "Client")

    # Bug-10936: ``CREATE SESSION MEMBER`` / ``DROP MEMBER`` (Excel's MDX
    # Calculated Measure / Member) define a member for the rest of the session.
    # The definition is only remembered here; a later statement that names the
    # member gets it back as a WITH MEMBER declaration (below) and is then an
    # ordinary statement for the calculated-member owner.
    try:
        _session_member_ddl = parse_session_member_statement(dax_statement)
    except MDXParserUnavailableError:
        _session_member_ddl = None
    if _session_member_ddl is not None:
        try:
            created = _session_member_ddl.created
            if created and is_reserved_measure_name(_mdx_measure_member_name(created.name)):
                raise ValueError("This measure name is reserved for native XMLA members.")
            await session_calc_members.apply_statement(
                session_id, catalog, dax_statement, _session_member_ddl,
            )
        except ValueError as exc:
            logger.info(
                "[XMLA-EXEC] stmt=%r -> session member refused: %s",
                dax_statement, exc,
            )
            return _soap_fault(str(exc), "Client")
        logger.info(
            "[XMLA-EXEC] stmt=%r -> session calculated members updated "
            "(session=%r)", dax_statement, session_id,
        )
        return _soap_response(
            '<tns:ExecuteResponse>'
            '<return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return>'
            '</tns:ExecuteResponse>',
            session_id=session_id,
        )
    _session_calc_members: list[dict[str, Any]] = []
    if session_id and not _is_dax_statement(dax_statement):
        try:
            _session_calc_members = await session_calc_members.session_members(session_id, catalog)
            dax_statement = session_calc_members.declare_in_statement(
                dax_statement,
                _session_calc_members,
            )
            if _session_calc_members and not nested:
                require_mdx_filter_member_limit(dax_statement)
        except MDXParserUnavailableError:
            pass
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")

    # Bug-5430: Power BI / Tabular clients issue DMV-style Execute statements
    # (``SELECT ... FROM $SYSTEM.TMSCHEMA_*``) to read the Tabular metadata
    # surface. Intercept before MDX translation — the parser does not
    # understand DMV SELECTs and would fault — and answer from model metadata.
    if _is_tmschema_dmv(dax_statement):
        return await _handle_tmschema_dmv(
            dax_statement, catalog, tenant_slug, jwt_token, session_id,
        )
    # Bug-10554: Power BI Desktop's navigator reads the schema rowsets as
    # ``SELECT ... FROM $SYSTEM.MDSCHEMA_*`` statements; answered by Discover.
    try:
        schema_query = schema_dmv.parse(dax_statement)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    if schema_query is not None:
        return await _handle_schema_dmv(
            method_el, schema_query, catalog, tenant_slug, jwt_token, session_id,
        )

    if not nested and session_cube_ddl is None:
        try:
            await check_gateway_query_ingress(tenant_slug)
        except GatewayQueryRateLimitExceeded as exc:
            return _soap_fault(
                str(exc), "Server", status_code=429,
                headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        except GatewayQueryAdmissionUnavailable as exc:
            return _soap_fault(
                str(exc), "Server", status_code=exc.status_code,
                headers={"Retry-After": "1"},
            )
        admitted_query_bearer.set(jwt_token)

    parent_scope = xmla_query_scope.get() if nested else {}
    parent_model = parent_scope.get("model_id")
    parent_version = parent_scope.get("deployed_versions", {}).get(parent_model)
    try:
        model_id, _project_id, persona, _exec_dvid, freshness_key, _ = await _resolve_fresh_model(
            catalog, tenant_slug, jwt_token,
        )
        if not model_id:
            return _unknown_catalog_fault(catalog, tenant_slug)
        if parent_version is not None and (parent_model, parent_version) != (model_id, _exec_dvid):
            return _soap_fault("The model deployment changed during XMLA Execute. Retry the request.", "Server")
    except AmbiguousCatalogError as exc:
        # Bug-9825: refuse rather than pick. Serving one of several models
        # that share a slug is how a workbook silently binds to the wrong
        # project. The fault names the collision so the user can reconnect
        # using the qualified identity from the catalog list.
        logger.warning("Ambiguous catalog %r: %s", exc.catalog, exc.matches)
        return _soap_fault(str(exc))
    except XmlaMetadataUnavailableError:
        return _metadata_unavailable_fault()
    except _discovery_httpx().HTTPStatusError as exc:
        return _xmla_request_error(exc)
    is_technical_view = _persona_includes_hidden(persona)
    persona_id = str(persona["id"]) if persona and persona.get("id") else None

    # Bug-9846: the SQL FROM table is the MODEL's slug, never the catalog
    # identity the client connected with. Resolved once here and threaded to
    # every statement builder below so the two cannot drift apart again.
    try:
        model_slug = await _resolve_model_slug(
            catalog, model_id, tenant_slug, jwt_token,
        )
    except ModelSlugUnresolvedError as exc:
        logger.warning("Execute refused: %s", exc)
        return _soap_fault(
            "The model behind this catalog could not be resolved to its "
            "source table. Please retry; if it persists, reconnect to the "
            "catalog.",
            "Server",
        )

    # Metadata classifies the result columns. Execute needs translation and
    # result roles even for auto-hidden join keys omitted by Discover. The
    # router binds every requested read against the caller's model; the display
    # field list is not its query vocabulary.
    metadata, execute_surface, _ = await _load_bound_model_metadata(
        model_id=model_id, project_id=_project_id,
        tenant_slug=tenant_slug, jwt_token=jwt_token,
        persona_id=persona_id, deployed_version_id=_exec_dvid,
        freshness_key=freshness_key,
    )
    if isinstance(metadata, XmlaMetadataUnavailableError):
        return _metadata_unavailable_fault()
    if isinstance(metadata, BaseException):
        return _xmla_request_error(metadata)
    measures_meta, dimensions_meta, hierarchy_defs = metadata
    if isinstance(execute_surface, BaseException):
        status = getattr(getattr(execute_surface, "response", None), "status_code", None)
        if status in (401, 403):
            return _xmla_request_error(execute_surface)
        if status != 409:
            logger.warning("Governed Execute field surface unavailable: %s", execute_surface)
            return _metadata_unavailable_fault()
        # A catalogue projection is not the explicit query's bind verdict.
        # Keep its requested scope and let Execute return the owner's refusal.
        execute_surface = {}
    real_measures = measures_meta
    _apply_glossary_descriptions(measures_meta, dimensions_meta, execute_surface)
    # Shared dimensions have no ordinary metadata row. Append the router's
    # protocol projection without narrowing the metadata needed for binding.
    dimension_ids = {str(dimension.get("id")) for dimension in dimensions_meta}
    dimensions_meta = dimensions_meta + [
        dimension for dimension in dimensions_from_field_surface([], execute_surface)
        if str(dimension.get("id")) not in dimension_ids
    ]

    async def _bind_served_session_cube(definition: SessionCubeStatement):
        # Private cubes bind over the same field surface as Discover. The
        # broader Execute metadata is for translating explicit saved queries.
        if not execute_surface:
            raise ValueError("The session cube's governed field surface is unavailable.")
        served_measures, served_dimensions, served_hierarchies = _catalogue_metadata_from_field_surface(
            measures_meta, dimensions_meta, hierarchy_defs, execute_surface,
        )
        view, explicit_dimensions = await _bind_session_cube(
            definition,
            served_measures + _build_trust_info_measures(),
            build_cube_dimensions(served_dimensions, served_hierarchies),
            namespace_measures=real_measures,
            model_id=model_id, model_slug=model_slug,
            jwt_token=jwt_token, persona_id=persona_id, deployed_version_id=_exec_dvid,
        )
        return view, served_dimensions + explicit_dimensions, served_hierarchies

    if session_cube_ddl is not None:
        try:
            if (len(session_cube_ddl.sources) != 1 or
                    session_cubes.object_name(session_cube_ddl.sources[0]).casefold()
                    not in {catalog.casefold(), model_slug.casefold()}):
                raise ValueError("The session cube must use the connected catalog's cube.")
            await _bind_served_session_cube(session_cube_ddl)
            await session_cubes.remember(session_id, catalog, session_cube_ddl)
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        return _soap_response(
            '<tns:ExecuteResponse><return>'
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:empty"/>'
            '</return></tns:ExecuteResponse>', session_id=session_id,
        )

    session_cube_query = None
    # The cube a result is read from, as its CubeInfo names it: the private
    # view's own name for a query FROM it (Bug-10927), else the catalogue.
    response_cube: str | None = None
    member_name_to_wire = None
    mdx_has_subselect = False
    member_result = not _is_dax_statement(dax_statement)
    if member_result:
        # A private cube is a session object, never another model/catalog.
        # Unknown private names must not fall through to the connected base.
        try:
            cube_statement = _parse_mdx_for_execute(dax_statement)
            mdx_has_subselect = cube_statement.subselect is not None
            while cube_statement.subselect is not None:
                cube_statement = cube_statement.subselect
            requested_cube = cube_statement.cube_name
            stored_cube = await session_cubes.lookup(session_id, catalog, requested_cube)
            if stored_cube is not None:
                view, source_dimensions, source_hierarchies = await _bind_served_session_cube(stored_cube[1])
                session_cube_query = _prepare_session_cube_query(
                    view, source_dimensions, source_hierarchies, model_slug,
                )
                response_cube = view.name
                await session_cubes.mark_served(session_id, catalog, view.name)
                if not nested:
                    # Excel names the view's members as SSAS does (Bug-10927):
                    # read them as the canonical names, answer in the SSAS form.
                    view_names = session_cube_names.GroupingNames(
                        session_cube_query,
                        schema_date=(await session_cubes.schema_dates(session_id, catalog)).get(view.name),
                    )
                    dax_statement = view_names.statement(dax_statement)
                    _session_view_names.set(view_names)
                    member_name_to_wire = view_names.to_wire
                measures_meta = view.measures
                dimensions_meta = session_cube_query.dimensions
                hierarchy_defs = session_cube_query.hierarchies
            elif requested_cube and requested_cube.casefold() not in {catalog.casefold(), model_slug.casefold()}:
                return _soap_fault(f"Cube '{requested_cube}' is not available in this session.", "Client")
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")

    # Wave C #11: XMLA <Parameters> → model session_vars (app.<name>). Parse the
    # scalar parameter block, reject any duplicate / malformed / table-valued /
    # expression-valued / UNDECLARED parameter as a SOAP client fault, and map each
    # declared parameter to app.<name>. The mapping is passed into EVERY query this
    # Execute generates (detail, subtotal, grand-total, secondary-grain) through
    # the single ``_execute_query`` wrapper below, so a new sub-query branch cannot
    # silently omit it. User values are NEVER substituted into the MDX text; they
    # only scope the existing row-security / default-filter resolver.
    #
    # B1 (decision #11 gap): this MUST run BEFORE the DRILLTHROUGH branch below.
    # A DRILLTHROUGH Execute is result-bearing exactly like a SELECT, so its detail
    # query has to be scoped by the same declared parameters, and a malformed /
    # duplicate / undeclared / table-valued <Parameters> on a DRILLTHROUGH must
    # FAULT here — never be silently ignored. ``_param_session_vars`` is threaded
    # into ``handle_drillthrough`` so the drill path and the MDX path share one
    # parameter contract.
    try:
        _xmla_params = _parse_xmla_parameters(method_el)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    _param_session_vars: dict[str, str] | None = None
    if _xmla_params:
        try:
            await get_model_parameters(
                model_id, tenant_slug, jwt_token, project_id=_project_id, supplied_names=list(_xmla_params),
                expected_deployed_version_id=_exec_dvid,
            )
        except ModelParameterAdmissionError as exc:
            return _soap_fault(str(exc), "Client")
        except Exception as exc:
            logger.error(
                "XMLA parameter admission could not reach the model "
                "parameters: %s", exc,
            )
            return _soap_fault(
                "Could not validate the supplied XMLA parameters against the model.",
                "Server",
            )
        _param_session_vars = {f"app.{n}": v for n, v in _xmla_params.items()}
        if _exec_dvid is not None:
            # KPI evaluation and member reads use the same request scope as
            # metadata. Nested Execute must retain the parent publication.
            scope = xmla_query_scope.get()
            xmla_query_scope.set({
                **scope,
                "model_id": model_id,
                "deployed_versions": {**scope.get("deployed_versions", {}), model_id: _exec_dvid},
            })

    def _ranked_children_values(*, include_with_members: bool) -> ValuesOf | None:
        # A grouping view refuses a ranking (Bug-11300). It must see the ranked
        # statement of each parent to do so, never their children alone.
        if session_cube_query is not None and session_cube_query.groupings:
            return None
        return _governed_set_values(
            method_el, tenant_slug, jwt_token, session_id,
            include_with_members=include_with_members, require_complete_result=True,
        )

    async def _source_execute(**kwargs):
        return await _execute_deployed_query(_exec_dvid, member_result=member_result, **kwargs)

    async def _execute_query(**kwargs):
        # Wave C #11: the SINGLE funnel for every query this Execute generates. The
        # XMLA parameter -> session_vars mapping is injected here so no sub-query
        # branch (detail / subtotal / grand-total / secondary-grain) can omit it.
        if _param_session_vars and not kwargs.get("session_vars"):
            kwargs["session_vars"] = _param_session_vars
        result = (await session_cube_query.execute(_source_execute, **kwargs)
                  if session_cube_query is not None else await _source_execute(**kwargs))
        if incomplete_result_message is not None and result.get("truncated"):
            raise _IncompleteExecuteResult(incomplete_result_message)
        return result

    async def _read_member_domain(key_dims, filters, detail, *, caption_dimension, extra_predicates=()):
        cap = _get_settings().MEMBER_DISCOVERY_LIMIT
        keys = ", ".join(_qi("postgresql", key) for key in key_dims)
        predicates = _build_where_sql_clauses(
            filters, lambda name: _qi("postgresql", name), dim_type_map=_dim_type_map_from_meta(dimensions_meta),
        )
        predicates.extend(extra_predicates)
        where = f" WHERE {' AND '.join(predicates)}" if predicates else ""
        sql = (
            f"SELECT {keys} FROM {_qi('postgresql', model_slug)}{where} "
            f"GROUP BY {keys} ORDER BY {keys} LIMIT {cap + 1}"
        )
        # The detail bind already selected the population. A dimension-only
        # lookup must retain it when several fact groups share the dimension.
        fact_group_id = detail.get("executed_fact_group_id")
        try:
            context = await _execute_query(
                model_id=model_id, sql=sql, tenant_slug=tenant_slug, jwt_token=jwt_token, protocol="jdbc",
                include_hidden=is_technical_view, persona_id=persona_id, caption_dimensions=[caption_dimension],
                **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}),
            )
        except _discovery_httpx().RequestError as exc:
            raise QueryRouterError("The governed member domain could not be read.", 503) from exc
        members = context.get("rows")
        if (context.get("truncated") is not False or not isinstance(members, list) or len(members) > cap
                or any(not isinstance(row, dict) or any(key not in row for key in key_dims) for row in members)
                or not set(key_dims).issubset(context.get("columns") or [])
                or (fact_group_id is not None and context.get("executed_fact_group_id") != fact_group_id)
                or any(detail.get(key) is None or context.get(key) != detail.get(key)
                       for key in ("executed_deployed_version_id", "executed_deploy_epoch"))):
            raise ValueError("The member domain requires a complete set from the executed model deployment.")
        return context

    async def _resolve_join_keys(names: set[str]):
        return await _requested_join_key_metadata(
            names - {str(field.get("name") or "").casefold()
                     for field in (*measures_meta, *dimensions_meta)},
            model_id=model_id, model_slug=model_slug, jwt_token=jwt_token,
            persona_id=persona_id, deployed_version_id=_exec_dvid,
        )

    if _is_dax_statement(dax_statement):
        # Bug-10554: DAX is planned by the one DAX translator and answered with
        # a tabular rowset; it never reaches the MDX pipeline below.
        return await _dax_answer(
            dax_statement, execute_query_fn=_execute_query, model_id=model_id,
            tenant_slug=tenant_slug, jwt_token=jwt_token, persona_id=persona_id,
            include_hidden=is_technical_view, measures_meta=measures_meta,
            dimensions_meta=dimensions_meta, hierarchy_defs=hierarchy_defs,
            model_slug=model_slug, session_id=session_id,
            source_text_order=session_cube_query is None,
            resolve_join_keys=_resolve_join_keys,
        )

    namespace_measures = measures_meta if session_cube_query is not None else real_measures
    kpi_surface_measures = ordinary_measure_catalogue(
        measures_meta if session_cube_query is not None else
        _measures_from_field_surface(real_measures, execute_surface) if execute_surface else [],
        namespace_measures,
    )
    addresses = ordinary_measure_addresses(kpi_surface_measures)

    checked_mdx_fields: set[str] = set()
    bound_join_key_dimensions: list[dict[str, Any]] = []

    async def _resolve_mdx_join_keys(names: set[str]) -> list[dict[str, Any]]:
        nonlocal measures_meta, dimensions_meta
        if session_cube_query is not None:
            return dimensions_meta
        names = names - checked_mdx_fields
        checked_mdx_fields.update(names)
        explicit_measures, explicit_dimensions = await _resolve_join_keys(names)
        measures_meta = measures_meta + explicit_measures
        dimensions_meta = dimensions_meta + explicit_dimensions
        bound_join_key_dimensions.extend(explicit_dimensions)
        return dimensions_meta

    hierarchy_cube_dims = build_cube_dimensions([], hierarchy_defs)
    hierarchy_wires = {hierarchy_unique_name_for(h).casefold() for h in hierarchy_cube_dims}
    hierarchy_names = {h["name"].casefold() for h in hierarchy_cube_dims}
    hierarchy_lookup_wires = hierarchy_wires | {
        _mdx_hierarchy_head(h["name"], h["name"]).casefold() for h in hierarchy_cube_dims
    }

    async def _prepare_mdx_hierarchies(statement: str) -> list[dict[str, Any]]:
        if session_cube_query is not None:
            return hierarchy_defs
        references = {
            parts: _mdx_hierarchy_head(*parts)
            for parts in _mdx_reference_heads(statement)
        }
        cube_dimensions = build_cube_dimensions(dimensions_meta, hierarchy_defs)
        admitted_wires = {hierarchy_unique_name_for(d).casefold() for d in cube_dimensions}
        await _resolve_mdx_join_keys({
            model_field_name_from_reference(parts).casefold()
            for parts, wire in references.items() if wire.casefold() not in hierarchy_lookup_wires
            and wire.casefold() not in admitted_wires
        })
        flat_references = {
            wire.casefold(): wire
            for (namespace, name), wire in references.items()
            if namespace.casefold() in {STANDALONE_GROUP_NAME.casefold(), TIME_GROUP_NAME.casefold()}
            and name.casefold() in hierarchy_names and wire.casefold() not in hierarchy_wires
        }
        if not hierarchy_names:
            return hierarchy_defs
        dimensions_by_wire = {hierarchy_unique_name_for(d).casefold(): d for d in dimensions_meta}
        dimensions_by_wire.update({
            hierarchy_unique_name_for(d).casefold(): d
            for d in cube_dimensions if d.get("source") != "hierarchy"
        })
        for identity, wire in flat_references.items():
            if identity not in dimensions_by_wire:
                raise ValueError(f"The dimension {wire} is unavailable.")
        return _mdx_hierarchies_for_flat_references(
            [dimension for wire, dimension in dimensions_by_wire.items()
             if wire not in hierarchy_wires and dimension.get("name", "").casefold() in hierarchy_names],
            dimensions_meta, hierarchy_defs, hierarchy_cube_dims,
        )

    def _scoped_member_levels(hierarchies: list[dict[str, Any]]):
        if session_cube_query is not None:
            return _member_level_maps(dimensions_meta, hierarchies)
        if not execute_surface:
            return _member_level_maps(bound_join_key_dimensions, [])
        _, dimensions, served_hierarchies = _catalogue_metadata_from_field_surface(
            [], dimensions_meta, hierarchies, execute_surface,
        )
        # Explicit join keys are deliberately absent from the browse surface.
        # Member resolution can use the router's separate, scoped bind verdict.
        surfaced_ids = {str(dimension.get("id")) for dimension in dimensions}
        return _member_level_maps(
            dimensions + [key for key in bound_join_key_dimensions if str(key.get("id")) not in surfaced_ids],
            served_hierarchies,
        )

    def _named_hierarchies() -> list[dict[str, Any]]:
        """The hierarchies a name can mean: those the caller's field list shows,
        then those only an explicit query can bind."""
        bound = build_cube_dimensions(dimensions_meta, hierarchy_defs)
        if session_cube_query is not None or not execute_surface:
            return bound
        _, dimensions, hierarchies = _catalogue_metadata_from_field_surface(
            [], dimensions_meta, hierarchy_defs, execute_surface,
        )
        served = build_cube_dimensions(dimensions, hierarchies)
        shown = {str(dimension.get("name") or "").casefold() for dimension in served}
        return served + [
            dimension for dimension in bound
            if str(dimension.get("name") or "").casefold() not in shown
        ]

    async def _report_member_levels(statement: str):
        return _scoped_member_levels(await _prepare_mdx_hierarchies(statement))

    execute_members = _governed_statement_executor(
        method_el, tenant_slug, jwt_token, session_id,
        incomplete_result_message="Member selection requires complete member results.",
    )

    verified_member_selections = _verified_member_selections.get()
    if verified_member_selections is None:
        verified_member_selections = {}

    async def resolve_slicer_members(statement, hierarchies=None, *, include_legacy=True):
        """Resolve saved references before a set or slicer translates them to predicates."""
        from datetime import datetime
        from src.dax.member_uname import UnresolvedMemberKeyPath

        parsed = parse_mdx_statement(statement)
        filter_spans = [parsed.where_span]
        if not parsed.axes and parsed.subselect is None and not parsed.is_drillthrough:
            where_nodes = parse_mdx_expression(parsed.where_text).nodes
            if (len(where_nodes) == 1 and where_nodes[0].kind == "ref"
                    and parse_member_uname(where_nodes[0].text)[2] != "measure"):
                # A lone dimension in an axis-free statement selects no cells.
                filter_spans.clear()
        axis_span = (parsed.select_statement_span[0], parsed.from_clause_span[0])
        if resolve_axis_selections:
            filter_spans.append(axis_span)
        subselect = parsed.subselect
        while subselect is not None:
            filter_spans.extend((
                subselect.where_span,
                (subselect.select_statement_span[0], subselect.from_clause_span[0]),
            ))
            subselect = subselect.subselect
        declared = {member.name.casefold() for member in parsed.with_members}
        declared.update(
            str(member.get("name") or "").casefold() for member in _session_calc_members or []
        )
        references = {
            (reference.node.start, reference.node.end): reference.node
            for reference in statement_references(statement)
            if not reference.declared and reference.node.kind == "ref"
        }
        # The expression parser also owns MDX inside StrTo* string arguments.
        expression_nodes = [node for expression in statement_expression_nodes(statement) or ()
                            for node in expression.walk()]
        references.update({(node.start, node.end): node for node in expression_nodes if node.kind == "ref"})
        # A name written back inside a StrTo* argument stays one string literal.
        literal_quotes = [(node.start, node.end, statement[node.start])
                          for node in expression_nodes if node.kind == "string"]
        candidates = []
        axis_captions: set[int] = set()
        for _, node in sorted(references.items()):
            member_end = next(
                (segment.start for segment in node.segments if segment.kind == "ident"),
                node.end,
            )
            member = statement[node.start:member_end].rstrip(". \t\r\n")
            if member.casefold() in declared:
                continue
            address = tuple(segment for segment in node.segments if segment.start < member_end)
            selection = "".join(("." if segment.dotted else "") + _bracket_text(segment) for segment in address)
            hierarchy, level, grammar, keys = parse_member_uname(selection)
            if any(isinstance(key, CalculatedGroupKey) for key in keys):
                if (
                    len(keys) <= 1
                    or not isinstance(keys[-1], CalculatedGroupKey)
                    or all(member_uname_typed_key_mask(selection)[:-1])
                ):
                    continue
            in_filter = any(start <= node.start < end for start, end in filter_spans)
            # On an axis a plain field's caption is read by the axis itself; a
            # hierarchy member needs its level and full path.
            on_axis = (
                not in_filter and not parsed.is_drillthrough
                and axis_span[0] <= node.start < axis_span[1]
            )
            qualified_caption = None
            if (in_filter or on_axis) and grammar == "invalid" and len(address) == 4 and _name_chain(address, 0, 4):
                # The slicer parser also accepts an explicitly level-qualified caption.
                first, second, level_segment, caption_segment = address
                selection = ".".join(_bracket_text(segment) for segment in (first, second, caption_segment))
                hierarchy, _, grammar, keys = parse_member_uname(selection)
                level = level_segment.text
                if grammar in {"caption", "all"}:
                    qualified_caption = caption_segment.text
                elif grammar == "key":
                    selection = qualify_member_uname(hierarchy, level, keys)
            if (in_filter or on_axis) and grammar == "invalid" and len(address) > 3:
                # Reading only its start would answer for the parent.
                raise ValueError(
                    f"The member {member} is written as a path of several names, which is not "
                    "supported. Write its unique name, or its level and its own caption, for "
                    "example [Geography].[Geography].[City].[London]."
                )
            wall_clock = (not nested or resolve_axis_selections) and grammar == "key" and any(
                isinstance(key, datetime) and key.utcoffset() is None for key in keys
            )
            legacy = include_legacy and on_axis and (
                qualified_caption is not None or grammar == "caption"
            ) or include_legacy and in_filter and (
                qualified_caption is not None
                or (grammar == "caption" and (
                    member_end == node.end
                    or restricts_by_children(node) and not axis_span[0] <= node.start < axis_span[1]
                ))
                # The drill-through handler verifies every keyed member of its
                # statement along the written path; checking it here as well
                # would re-read it without the typed ancestors it was written with.
                or (grammar == "key" and not parsed.is_drillthrough
                    and not all(member_uname_typed_key_mask(selection)))
            )
            if legacy or wall_clock:
                candidates.append((node.start, member, selection, hierarchy, level, qualified_caption, legacy))
                if on_axis and not wall_clock:
                    axis_captions.add(node.start)
        if candidates:
            if hierarchies is None:
                hierarchies = await _prepare_mdx_hierarchies(statement)
            flat_levels, hierarchy_levels = _scoped_member_levels(hierarchies)

            def names_a_level(selection: str) -> bool:
                # [Dim].[Hier].[Quarter] names the level when the hierarchy has
                # one, as in Descendants(<set>, [Dim].[Hier].[Quarter]).
                wire, level, grammar, keys = parse_member_uname(selection)
                if grammar != "caption" or level is not None or len(keys) != 1:
                    return False
                scoped = hierarchy_levels.get(wire.casefold())
                levels = {*(scoped[1] if scoped else ()), *flat_levels.get(wire.casefold(), ())}
                return keys[0].casefold() in {name.casefold() for name in levels}

            candidates = [
                candidate for candidate in candidates
                if (candidate[5] is not None or not names_a_level(candidate[2])) and (
                    candidate[0] not in axis_captions
                    or len(hierarchy_levels.get(candidate[3].casefold(), (None, ()))[1]) > 1
                )
            ]
        if candidates:
            measure_names = {measure_address(measure).casefold() for measure in kpi_surface_measures}
            measure_names.update(address.casefold() for address in addresses)
            scope_measures = {}
            for expression in [*(axis.raw_expr for axis in parsed.axes), parsed.where_text]:
                for reference in expression_references(expression, include_single_quoted_bodies=False):
                    _, _, kind, keys = parse_member_uname(reference.node.text)
                    if kind == "measure" and keys[0].casefold() in measure_names:
                        scope_measures.setdefault(keys[0].casefold(), reference.node.text)
            use_measure_scope = bool(scope_measures) and any(candidate[-1] for candidate in candidates)

            async def execute_slicer_probe(probe: str) -> str:
                if not use_measure_scope:
                    return await execute_members(probe)
                # Keep the request's measures in the governed bind so the
                # router can select its fact group. The member axis has no
                # NON EMPTY and this read never uses the measures as filters.
                start, _ = parse_mdx_statement(probe).from_clause_span
                lookup = f"{probe[:start].rstrip()}, {{{', '.join(scope_measures.values())}}} ON 1 {probe[start:]}"
                return await execute_members(lookup, member_domain_probe=True)

            paths = MemberCanonicalizer(
                statement, hierarchy_levels, execute_slicer_probe, flat_levels=flat_levels,
            )
            selections = list(dict.fromkeys(
                selection for _, member, selection, _, _, caption, _ in candidates
                if caption is None and member not in verified_member_selections
            ))
            try:
                resolved_selections = dict(zip(
                    selections, await paths.coordinates(selections), strict=True,
                ))
            except UnresolvedMemberKeyPath as exc:
                raise ValueError(
                    "The saved member could not be resolved. Select the member again."
                ) from exc
            for start, member, selection, hierarchy, level, caption, legacy in reversed(candidates):
                if member not in verified_member_selections:
                    try:
                        resolved = (
                            resolved_selections[selection] if caption is None else
                            await paths.level_caption(hierarchy, level, caption)
                        )
                    except UnresolvedMemberKeyPath as exc:
                        raise ValueError(
                            "The saved member could not be resolved. Select the member again."
                        ) from exc
                    wire, resolved_level, _, keys = parse_member_uname(resolved)
                    if level is not None:
                        if resolved_level is None:
                            if level.casefold() not in flat_levels.get(hierarchy.casefold(), ()):
                                raise ValueError(f"The member {member} has no available level.")
                            # Keep the explicit flat qualifier used by range endpoints.
                            resolved = qualify_member_uname(wire, level, keys)
                        elif resolved_level.casefold() != level.casefold():
                            raise ValueError(f"The saved member {member} needs a complete hierarchy path.")
                    resolved = hierarchy + resolved[len(wire):]
                    verified_member_selections[member] = resolved if legacy else member
                    verified_member_selections.setdefault(resolved, resolved)
                replacement = verified_member_selections[member]
                if replacement == member:
                    continue
                quote = next((quote for begin, end, quote in literal_quotes if begin < start < end), None)
                if quote is not None:
                    replacement = encode_mdx_string_body(replacement, quote)
                statement = statement[:start] + replacement + statement[start + len(member):]
        if include_legacy and "children" in statement.casefold():
            if hierarchies is None:
                hierarchies = await _prepare_mdx_hierarchies(statement)
            statement = apply_children_restrictions(
                statement, _scoped_member_levels(hierarchies)[1],
                [str(member.get("definition") or "") for member in _session_calc_members or []],
            )
        return statement

    async def _assert_no_ambiguous_plain_calc_group_refs(
        statement, hierarchies=None, *, before_set_reduction: bool = False,
    ):
        """Refuse plain flat member references that collide with an Aggregate group."""
        from src.dax.mdx_calc_members import (
            ambiguous_plain_calc_group_error,
            parse_calc_members,
            plain_aggregate_group_references,
            selected_aggregate_axis_members,
        )
        from shared.type_family import is_boolean, is_datetime, is_numeric

        parsed = parse_mdx_statement(statement)
        if parsed.has_error or not parsed.with_members:
            return
        dim_with_members = []
        for wm in parsed.with_members:
            parsed_name = parse_mdx_expression(wm.name)
            if (
                not parsed_name.has_error
                and len(parsed_name.nodes) == 1
                and parsed_name.nodes[0].kind == "ref"
                and parsed_name.nodes[0].segments
                and parsed_name.nodes[0].segments[0].text.casefold() == "measures"
            ):
                continue
            dim_with_members.append(wm)
        if not dim_with_members:
            return
        if before_set_reduction and (parsed.with_sets or has_set_valued_slicer(statement)):
            dim_calcs = []
            for wm in dim_with_members:
                try:
                    dim_calcs.extend(parse_calc_members([wm]))
                except ValueError:
                    # A statement set or Excel's Aggregate slicer may still need
                    # governed expansion. Other groups must pass the early check.
                    if not parsed.with_sets and not _slicer_references_member(parsed.where_text, wm.name):
                        raise
        else:
            dim_calcs = parse_calc_members(dim_with_members)
        candidates = plain_aggregate_group_references(statement, dim_calcs)
        if not candidates:
            return
        # Validate axis set structure before probing the member domain so
        # unsupported set combinations still fail without running queries.
        for axis in parsed.axes:
            if axis.raw_expr:
                selected_aggregate_axis_members(axis.raw_expr, dim_calcs)
        if hierarchies is None:
            hierarchies = await _prepare_mdx_hierarchies(statement)
        flat_levels, hierarchy_levels = _scoped_member_levels(hierarchies)
        if not hierarchy_levels:
            flat_levels, hierarchy_levels = _member_level_maps(dimensions_meta, hierarchies)
        paths = MemberCanonicalizer(
            statement, hierarchy_levels, execute_members, flat_levels=flat_levels,
        )
        resolver = paths._resolver()
        dim_types = _dim_type_map_from_meta(dimensions_meta)
        for calc, address, ref_text, _node in candidates:
            hier_bracket = (
                f"[{address[0].text.replace(']', ']]')}]."
                f"[{address[1].text.replace(']', ']]')}]"
            )
            scoped = hierarchy_levels.get(hier_bracket.casefold())
            if scoped is None:
                dim_token = f".[{address[1].text.replace(']', ']]')}]".casefold()
                scoped = next(
                    (
                        entry for key, entry in hierarchy_levels.items()
                        if len(entry[1]) == 1 and key.casefold().endswith(dim_token)
                    ),
                    None,
                )
            if scoped is None:
                continue
            wire, levels = scoped
            if len(levels) != 1:
                continue
            if len(address) == 4 and address[2].text.casefold() not in flat_levels.get(wire.casefold(), ()):
                continue
            ref_token = address[-1].text
            spellings = list(dict.fromkeys([ref_token, calc.name]))
            # Only a text field can hold a member under this name. The router
            # refuses to compare another type with text.
            if not (is_numeric(dim_types.get(levels[0])) or is_datetime(dim_types.get(levels[0]))
                    or is_boolean(dim_types.get(levels[0]))):
                await resolver.prime_flat_names(wire, spellings)
            primed = resolver._flat_names.get(wire.casefold(), {})
            if any(primed.get(spelling) for spelling in spellings):
                raise ambiguous_plain_calc_group_error(ref_text, calc)
            index, domain = await resolver._load_siblings(wire, None)
            folded_targets = {s.casefold() for s in spellings}
            if (
                any(index.name_matches(spelling) for spelling in spellings)
                or any(
                    (isinstance(path[-1], str) and path[-1].casefold() in folded_targets)
                    or (caption is not None and caption.casefold() in folded_targets)
                    for path, caption in domain.values()
                )
            ):
                raise ambiguous_plain_calc_group_error(ref_text, calc)

    _checked_plain_calc_group_statement: str | None = None

    async def verify_covered_slicer_members(statement, hierarchies, dimension_map):
        parsed = _parse_mdx_without_comments(statement)
        subselect = parsed.subselect
        covered: set[str] = set()
        while subselect is not None:
            for axis in subselect.axes:
                subselect_axis_population(axis.raw_expr, *dimension_map, covered_members=covered)
            subselect = subselect.subselect
        if covered:
            flat_levels, hierarchy_levels = _scoped_member_levels(hierarchies)
            paths = MemberCanonicalizer(
                statement, hierarchy_levels, execute_members, flat_levels=flat_levels,
            )
            calculated = {member.name.casefold() for member in parsed.with_members}
            for member in sorted(covered):
                if member.casefold() in calculated or any(
                    isinstance(key, CalculatedGroupKey) for key in parse_member_uname(member)[3]
                ):
                    raise ValueError("A complete level cannot cover an explicit calculated member.")
            await paths.coordinates(sorted(covered))

    # Bug-5499: fetch saved named sets and inline their expressions into the
    # MDX statement BEFORE any axis extraction, SQL translation, or response
    # building. When a BI tool places a saved named set onto an axis, the MDX
    # references the set by name (e.g. `{[Top Customers]} ON ROWS`). Without
    # inlining, the axis extractors see a bare name — not a dimension or
    # measure reference — so the axis renders empty.
    execute_named_sets: list[dict[str, Any]] = []
    report_filters = None
    try:
        _named_set_candidates = named_set_reference_candidates(dax_statement)
    except (MDXParserUnavailableError, ValueError) as exc:
        return _soap_fault(str(exc), "Client")
    try:
        if _named_set_candidates:
            execute_named_sets = await get_model_named_sets(
                model_id, tenant_slug, jwt_token, project_id=_project_id,
                persona_id=persona_id,
                reference_names=sorted(_named_set_candidates),
            )
    except Exception as exc:
        # Bug-7254: fail CLOSED on a named-set fetch failure. The previous
        # behavior silently swallowed the error (DEBUG log only) and proceeded
        # with no set inlining; any query referencing a named set then returned
        # empty axes that looked like "no data" -- a silent fail-open that
        # confused users into thinking the data was missing. Re-raising makes
        # the fetch failure visible as a query error (the BI client shows a
        # server error, not a deceptive empty result). Models with NO named
        # sets return an empty list (not an error), so this only fires on
        # actual API/network failures.
        logger.error(
            "XMLA Execute refused for model=%s persona=%s: the saved named-set "
            "catalogue was required but could not be checked (%s: %s). No "
            "query was executed (Bug-7254, Bug-9979).",
            model_id,
            persona_id or "automatic",
            type(exc).__name__,
            exc,
        )
        # Bug-8384: sending ``deployed_only=true`` made 409
        # DEPLOYED_SNAPSHOT_INVALID a reachable outcome on THIS call, where it
        # previously could not occur. A bare re-raise leaves the route as an
        # unformatted HTTP 500 (``dispatch_xmla`` only converts a downstream
        # 401), so Excel shows a generic "connection lost" carrying none of the
        # diagnosis — while a fresh Discover against the SAME broken model
        # returns a clear fault. Return the same readable fault here so the two
        # surfaces agree instead of contradicting each other.
        if isinstance(exc, _discovery_httpx().HTTPStatusError):
            if exc.response.status_code in (401, 403):
                return _xmla_request_error(exc)
            if exc.response.status_code == 409:
                return _named_set_conflict_fault(catalog, exc.response)
        return _metadata_unavailable_fault(
            "The saved named-set catalogue could not be checked, so this query "
            "was refused. Retry the request; if it continues, ask an "
            "administrator to check the gateway and model-service logs.",
        )
    if _named_set_candidates:
        fields, _, _ = _build_hierarchy_dimension_map(dimensions_meta, hierarchy_defs)
        known_fields = _single_name_references(dimensions_meta, hierarchy_defs, fields)
        known_sets = {
            ns["name"].lower() for ns in execute_named_sets if ns.get("list_type") != "sql_fixed"
        }
        unresolved = sorted(
            name for name in _named_set_candidates - known_sets if name.casefold() not in known_fields
        )
        if unresolved:
            return _unresolved_named_set_fault(_written_set_name(dax_statement, unresolved[0]))
    # A hierarchy named without its dimension means its full name in every step below.
    try:
        dax_statement, execute_named_sets, _session_calc_members = _with_full_hierarchy_names(
            dax_statement, execute_named_sets, _session_calc_members, _named_hierarchies(),
        )
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    if mdx_has_subselect and any(name in dax_statement.casefold() for name in ("iif", "nonempty")):
        try:
            flat_levels, hierarchy_levels = await _report_member_levels(dax_statement)
            conditional_paths = MemberCanonicalizer(
                dax_statement, hierarchy_levels, execute_members, flat_levels=flat_levels,
            )
            dax_statement = await resolve_subselect_conditionals(
                dax_statement,
                lambda context: _governed_set_evaluator(
                    method_el, context, tenant_slug, jwt_token, session_id,
                    include_with_members=True,
                    resolve_axis_selections=True,
                    incomplete_result_message="Subselect evaluation requires a complete member set.",
                ),
                lambda context: _governed_non_empty_evaluator(
                    method_el, context, tenant_slug, jwt_token, session_id,
                ),
                flat_levels=flat_levels,
                member_paths=conditional_paths,
            )
            # The members written back were resolved against this request's
            # member domain; the slicer check must not read them again.
            verified_member_selections.update(
                (name, name) for name in conditional_paths.verified_coordinates()
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
    try:
        dax_statement = await resolve_slicer_members(dax_statement, include_legacy=False)
    except _NestedExecuteFault as exc:
        return exc.response
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    # Bug-9883: Excel places a saved set by evaluating it alone (no measure,
    # CELL PROPERTIES CELL_ORDINAL). Decided before inlining, which brings the
    # set's ranking measure into the statement.
    _set_member_probe = bool(execute_named_sets) and "[measures]" not in (
        dax_statement.lower()
    ) and any(
        _mdx_references_named_set(dax_statement, ns.get("name", ""))
        for ns in execute_named_sets
    )
    if execute_named_sets:
        try:
            dax_statement = await _resolve_named_set_report_filters(
                dax_statement, execute_named_sets,
                lambda context: _governed_set_evaluator(
                    method_el, context, tenant_slug, jwt_token, session_id,
                    include_with_members=True,
                    resolve_axis_selections=True,
                    incomplete_result_message="Report filter evaluation requires a complete member set.",
                ),
                lambda context: _governed_non_empty_evaluator(
                    method_el, context, tenant_slug, jwt_token, session_id,
                ),
                _report_member_levels, execute_members,
                _ranked_children_values(include_with_members=True),
            )
            # Membership and cells use this same resolved report population.
            # Inlining adds the chosen set's own axis restriction afterwards.
            report_hierarchies = await _prepare_mdx_hierarchies(dax_statement)
            report = _normalize_wire_mdx(
                await resolve_slicer_members(dax_statement, report_hierarchies), dimensions_meta, report_hierarchies,
            )
            names, levels, defaults = _build_hierarchy_dimension_map(dimensions_meta, report_hierarchies)
            await verify_covered_slicer_members(report, report_hierarchies, (names, levels, defaults))
            report_filters = _mdx_report_filter_scope(report, names, levels, defaults)
            _merge_mdx_member_filter_scope(
                report_filters[0],
                _mdx_extract_axis_member_filters(
                    _mdx_axis_expr(report, 0) + " " + _mdx_axis_expr(report, 1), names,
                    hierarchy_level_dim_map=levels, hierarchy_default_dim_map=defaults,
                ),
                context="report axis selections",
            )
            execute_named_sets = await _calculated_sets_from_router(
                dax_statement, execute_named_sets,
                model_id=model_id, model_slug=model_slug, tenant_slug=tenant_slug,
                jwt_token=jwt_token, persona_id=persona_id, include_hidden=is_technical_view,
                resolve_dimensions=_resolve_mdx_join_keys,
                hierarchy_names=hierarchy_names,
                model_filters=_build_where_sql_clauses(
                    report_filters[0], lambda name: _qi("postgresql", name),
                    dim_type_map=_dim_type_map_from_meta(dimensions_meta),
                ),
                execute=_execute_query,
            )
            dax_statement = _keep_ranked_set_order(dax_statement, execute_named_sets)
            dax_statement = _inline_named_sets(
                dax_statement, execute_named_sets,
                measure_addresses={name.lower(): address for name, address in addresses.items()},
            )
            if not nested:
                # The members of a saved list count like members typed by hand.
                require_mdx_filter_member_limit(dax_statement)
        except QueryRouterError as exc:
            return _router_error_fault(exc)
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        logger.debug(
            "[XMLA-EXEC] inlined %d named set(s) into MDX",
            len(execute_named_sets),
        )

    try:
        hierarchy_defs = await _prepare_mdx_hierarchies(dax_statement)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")

    ranked_crossjoin_members: dict[str, int] | None = None
    ranked_non_empty_positions: tuple[int, set[tuple[str, ...]]] | None = None
    if not _is_dax_statement(dax_statement):
        # Bug-10925: the filter list Excel reopens over an existing selection
        # asks for the ticked members with their ancestors and the number of
        # children of each. It is answered from the member statements this
        # path already serves, before the set reducer below would read its
        # per-member children count as one fixed number.
        _tree_request = match_filter_tree_statement(dax_statement)
        if _tree_request is not None:
            try:
                _tree_answer = await answer_filter_tree(
                    _tree_request, dax_statement,
                    _set_eval_from_clause(dax_statement),
                    execute_members,
                )
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> filter tree refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")
            logger.info(
                "[XMLA-EXEC] stmt=%r -> filter tree answered from member lists",
                dax_statement[:2000],
            )
            return _soap_response(
                f'<tns:ExecuteResponse>{_tree_answer}</tns:ExecuteResponse>',
                session_id=session_id,
            )
        # Bug-10924: the first and last date of a field, which Excel asks for
        # before it draws a Timeline, is a question about the field's members.
        _bounds_request = match_timeline_bounds_statement(dax_statement)
        if _bounds_request is not None:
            try:
                _bounds_answer = await answer_timeline_bounds(
                    _bounds_request, dax_statement,
                    _set_eval_from_clause(dax_statement),
                    _governed_statement_executor(method_el, tenant_slug, jwt_token, session_id),
                    _governed_member_bounds(method_el, tenant_slug, jwt_token, session_id),
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> timeline bounds refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")
            logger.info(
                "[XMLA-EXEC] stmt=%r -> timeline bounds answered from the first and last member",
                dax_statement[:2000],
            )
            return _soap_response(
                f'<tns:ExecuteResponse>{_bounds_answer}</tns:ExecuteResponse>',
                session_id=session_id,
            )
        # ``<H>.CurrentMember.Children`` with nothing iterating over <H> is the
        # children of its default member, the All member.
        dax_statement = default_current_member_children(dax_statement)
        _set_flat_levels, _set_hierarchy_levels = _scoped_member_levels(hierarchy_defs)
        dax_statement = plan_nested_level_sets(
            dax_statement, _set_hierarchy_levels, _set_flat_levels, refuse=False,
        )

        # Bug-11508: Excel's Top 10 filter on a field is a subselect that names
        # its parent set inline (Generate(<set> AS [XL_Filter_Set_0], ...)).
        # Each parent's ranked children are evaluated through this governed
        # path in the subselect's context and written out as members.
        if has_value_filter_sets(dax_statement):
            try:
                dax_statement = await resolve_value_filter_sets(
                    dax_statement,
                    lambda context: _governed_set_evaluator(
                        method_el, context, tenant_slug, jwt_token, session_id,
                        resolve_axis_selections=True,
                        incomplete_result_message=_INCOMPLETE_RANKING_RESULT,
                    ),
                    _ranked_parent_budget.get(),
                    _ranked_children_values(include_with_members=False),
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> value filter refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")

        # Refuse ambiguous plain flat member references before set expansion
        # so neither inline nor session calculated groups silently redirect them.
        try:
            await _assert_no_ambiguous_plain_calc_group_refs(
                dax_statement, hierarchy_defs, before_set_reduction=True,
            )
            if not has_statement_sets(dax_statement):
                _checked_plain_calc_group_statement = _normalize_wire_mdx(
                    dax_statement, dimensions_meta, hierarchy_defs,
                )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.info(
                "[XMLA-EXEC] stmt=%r -> ambiguous calculated group reference refused: %s",
                dax_statement, exc,
            )
            return _soap_fault(str(exc), "Client")

        # Bug-10937: the statement's own named sets (WITH SET) are evaluated
        # once and written out as their members, so nothing downstream meets
        # a set name it does not know. Excel draws a slicer with such a
        # statement; its "has data" set is NonEmpty over exactly the measures
        # the statement names (with none: the members that exist, Bug-10965).
        statement_sets = has_statement_sets(dax_statement)
        uses_member_identity = statement_sets or "currentmember" in dax_statement.casefold()
        if uses_member_identity:
            flat_levels, hierarchy_levels = _scoped_member_levels(hierarchy_defs)
            member_paths = MemberCanonicalizer(
                dax_statement, hierarchy_levels, execute_members, flat_levels=flat_levels,
            )
        if statement_sets:
            try:
                dax_statement = await resolve_statement_sets(
                    dax_statement,
                    _governed_set_evaluator(
                        method_el, dax_statement, tenant_slug, jwt_token, session_id,
                        include_with_members=True,
                        resolve_axis_selections=True,
                        incomplete_result_message="Statement set evaluation requires complete member results.",
                    ),
                    _governed_non_empty_evaluator(
                        method_el, dax_statement, tenant_slug, jwt_token, session_id,
                    ),
                    flat_levels=flat_levels,
                    member_paths=member_paths,
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> statement set refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")
        try:
            refuse_lost_totals(dax_statement, _set_hierarchy_levels)
            refuse_unread_drills(dax_statement, _set_hierarchy_levels)
            dax_statement = resolve_plain_generate(dax_statement)
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        # Rank the set before another dimension adds detail to the result.
        # Do this before reducing value filters inside the ranked operand.
        if re.search(r"\b(?:TopCount|BottomCount)\s*\(", dax_statement, re.IGNORECASE):
            try:
                dax_statement, ranked_crossjoin_members, ranked_non_empty_positions = await _resolve_topn_breakdown(
                    dax_statement, dimensions_meta, hierarchy_defs,
                    _governed_set_evaluator(
                        method_el, dax_statement, tenant_slug, jwt_token, session_id,
                        incomplete_result_message=_INCOMPLETE_RANKING_RESULT,
                    ),
                    _governed_set_values(
                        method_el, tenant_slug, jwt_token, session_id,
                        include_with_members=True, require_complete_result=True,
                        complete_rank_candidates=True,
                    ),
                    _governed_set_values(
                        method_el, tenant_slug, jwt_token, session_id,
                        include_with_members=True, require_complete_result=True, presence_only=True,
                    ),
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                return _soap_fault(str(exc), "Client")

        # An inner value Filter chooses members at its own grain before the
        # surrounding CrossJoin adds another independent coordinate.
        if has_nested_value_filters(dax_statement):
            try:
                dax_statement = await resolve_nested_value_filters(
                    dax_statement,
                    lambda context: _governed_set_evaluator(
                        method_el, context, tenant_slug, jwt_token, session_id,
                        incomplete_result_message="A set that is a part of another set needs its complete member list.",
                    ),
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                return _soap_fault(str(exc), "Client")
        # Bug-12846: TopPercent / TopSum / BottomPercent / BottomSum and Order
        # are written out as the members they choose, ranked by values this
        # governed path returns for the caller.
        if has_ranked_sets(dax_statement):
            try:
                dax_statement = await reduce_ranked_sets(
                    dax_statement,
                    _governed_set_values(method_el, tenant_slug, jwt_token, session_id),
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> ranked set refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")
        dax_statement = write_out_joined_sets(dax_statement)
        # A measure that tests the current member against a set (1 = in the
        # set) follows from the member on the row, not from data.
        _member_tests = match_member_in_set(dax_statement) if uses_member_identity else []
        if _member_tests:
            try:
                _tests_answer = await answer_member_in_set(
                    _member_tests, dax_statement,
                    _governed_statement_executor(method_el, tenant_slug, jwt_token, session_id),
                    flat_levels=flat_levels,
                    member_paths=member_paths,
                )
            except _NestedExecuteFault as exc:
                return exc.response
            except ValueError as exc:
                logger.info(
                    "[XMLA-EXEC] stmt=%r -> member test refused: %s",
                    dax_statement, exc,
                )
                return _soap_fault(str(exc), "Client")
            logger.info(
                "[XMLA-EXEC] stmt=%r -> member test answered from the set's members",
                dax_statement[:2000],
            )
            return _soap_response(
                f'<tns:ExecuteResponse>{_tests_answer}</tns:ExecuteResponse>',
                session_id=session_id,
            )

    # Bug-9883: Excel's CUBESET / CUBERANKEDMEMBER address a set by size and
    # position -- ``COUNT(<set>)`` and ``HEAD(<set>, n)``. The translator has no
    # notion of either (HEAD was dropped, so every member came back; COUNT was
    # NULL), so reduce them here, after named-set inlining and while the
    # statement is still in the client's wire grammar. Each set operand is
    # evaluated through this same governed Execute path; only the member list it
    # returns is sliced or counted.
    if not _is_dax_statement(dax_statement) and has_set_position_functions(dax_statement):
        try:
            # Bug-10807 / CG-01: validate the authored calculation before
            # Head/Rank reduction can discard its arithmetic or query a set.
            # The same calculation owner validates the reduced statement below.
            from src.dax.mdx_calc_members import parse_calc_members

            _pre_reduction_calcs = parse_calc_members(
                _parse_mdx_for_execute(dax_statement).with_members,
                before_set_reduction=True,
            )
            dax_statement = await reduce_set_position_functions(
                dax_statement,
                _governed_set_evaluator(
                    method_el, dax_statement, tenant_slug, jwt_token, session_id,
                ),
                calculation_members=_pre_reduction_calcs,
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.info(
                "[XMLA-EXEC] stmt=%r -> set function refused: %s",
                dax_statement, exc,
            )
            return _soap_fault(str(exc), "Client")

    # Bug-10537: a set-valued slicer -- CUBEVALUE over a CUBESET sends
    # AGGREGATE(<set>) as the slicer; a saved set in WHERE inlines to TopCount
    # -- is replaced by the members the set evaluates to, through the same
    # governed Execute path, in the cube context (saved sets are published as
    # static). The value query then filters on exactly those members.
    if has_set_valued_slicer(_strip_leading_mdx_comments(dax_statement)):
        try:
            dax_statement = await reduce_set_slicers(
                dax_statement,
                _governed_set_evaluator(
                    method_el, _cube_context_statement(dax_statement),
                    tenant_slug, jwt_token, session_id,
                    resolve_axis_selections=True,
                ),
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.info("[XMLA-EXEC] set slicer refused: %s", exc)
            return _soap_fault(str(exc), "Client")

    # Bug-9771: Excel addresses grouped fields by their conformant WIRE name
    # (`[Dimensions].[account_type]`), but every parser, member resolver and
    # axis builder downstream works in the INTERNAL `[Name].[Name]` grammar.
    # Normalise ONCE here, AFTER named-set inlining — a saved set's stored
    # expression is spliced in above, so normalising before the splice would
    # let any set referencing a grouped field bypass this bridge entirely
    # (this model ships 6 deployed named sets, so that path is reachable).
    # Everything downstream — MDX parsing, axis extraction, SQL translation,
    # DRILLTHROUGH dispatch — reads the normalised statement. The outbound half
    # lives in `mdx_execute.build_real_execute_response`.
    # The client's wire statement, for the listed-member answer below.
    try:
        dax_statement = await resolve_slicer_members(dax_statement, hierarchy_defs)
        if not _is_dax_statement(dax_statement):
            _set_flat_levels, _set_hierarchy_levels = _scoped_member_levels(hierarchy_defs)
            dax_statement = plan_nested_level_sets(
                dax_statement, _set_hierarchy_levels, _set_flat_levels, refuse=True,
            )
    except _NestedExecuteFault as exc:
        return exc.response
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    _wire_statement = dax_statement
    dax_statement = _normalize_wire_mdx(
        dax_statement, dimensions_meta, hierarchy_defs,
    )
    if _session_calc_members and not _is_dax_statement(dax_statement):
        try:
            _normalized_session_members = [
                {
                    **member,
                    "name": _normalize_wire_mdx(member["name"], dimensions_meta, hierarchy_defs),
                    "definition": _normalize_wire_mdx(member["definition"], dimensions_meta, hierarchy_defs),
                }
                for member in _session_calc_members
            ]
            dax_statement = session_calc_members.declare_in_statement(
                dax_statement, _normalized_session_members,
            )
        except MDXParserUnavailableError:
            pass
    if not _is_dax_statement(dax_statement) and dax_statement != _checked_plain_calc_group_statement:
        try:
            await _assert_no_ambiguous_plain_calc_group_refs(dax_statement, hierarchy_defs)
            _checked_plain_calc_group_statement = dax_statement
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.info(
                "[XMLA-EXEC] stmt=%r -> ambiguous calculated group reference refused: %s",
                dax_statement, exc,
            )
            return _soap_fault(str(exc), "Client")
    if calculation_context is not None:
        calculation_context = _normalize_wire_mdx(
            calculation_context, dimensions_meta, hierarchy_defs,
        )
    try:
        _assert_slicer_is_translatable(dax_statement)
    except ValueError as exc:
        logger.info("[XMLA-EXEC] slicer refused: %s", exc)
        return _soap_fault(str(exc), "Client")

    (
        dim_names,
        hierarchy_level_dim_map,
        hierarchy_default_dim_map,
    ) = _build_hierarchy_dimension_map(dimensions_meta, hierarchy_defs)

    # MDX DRILLTHROUGH — route through the semantic drill-through pipeline
    # instead of the normal MDX→SQL translation. Excel sends DRILLTHROUGH
    # on double-click; the response is a flat Rowset, not MDDataSet.
    # Wave C #3: the structured MDX parser is the ADMISSION AUTHORITY. A syntax
    # error / unsupported construct (has_error) or an unavailable parser fails
    # closed here as a SOAP client fault — a malformed statement never reaches the
    # regex translator via a "fallback interpretation". Normal SELECT now follows
    # the same law DRILLTHROUGH and WITH MEMBER/SET already do.
    try:
        parsed_mdx = _parse_mdx_for_execute(dax_statement)
        kpi_functions = find_kpi_member_functions(dax_statement)
        if parsed_mdx.subselect is not None:
            await verify_covered_slicer_members(
                dax_statement, hierarchy_defs,
                (dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map),
            )
    except _NestedExecuteFault as exc:
        return exc.response
    except ValueError as exc:
        # The whole statement: this line is how an unsupported client
        # statement is identified.
        logger.info("[XMLA-EXEC] stmt=%r -> refused: %s", dax_statement, exc)
        return _soap_fault(str(exc), "Client")
    requested_kpi_support = []
    probe_targets = []
    if not _is_dax_statement(dax_statement):
        declared = {
            _mdx_measure_member_name(member.name).strip().casefold()
            for member in (*parsed_mdx.with_members, *parsed_mdx.incomplete_with_members)
        }
        if any(is_kpi_support_name(name) for name in declared):
            return _soap_fault("This measure name is reserved for native KPI members.", "Client")
        if any(is_ordinary_measure_address(name) for name in declared):
            return _soap_fault("This measure name is reserved for native XMLA members.", "Client")
        measure_names = _statement_measure_names(dax_statement, include_bare=True)
        if not parsed_mdx.where_text.strip() and not parsed_mdx.contains_subselect:
            probe_targets = member_metadata_probe_targets(
                _mdx_declared_calc_measures(dax_statement),
                _mdx_measure_refs_any_form(
                    _mdx_axis_expr(dax_statement, 0) + " " + _mdx_axis_expr(dax_statement, 1)
                ),
            )
        caption_name = next((
            name for name in measure_names if is_legacy_kpi_name(name)
            and not is_ordinary_measure_address(name)
            and name.strip().casefold() not in declared
        ), None)
        if caption_name is not None:
            return _soap_fault(
                f"Cannot verify '{caption_name}' as a saved KPI member. "
                "Refresh the connection and reselect the intended KPI's Goal or Status in the "
                "PivotTable field list. For a cube formula, use CUBEKPIMEMBER with the KPI's "
                "published name.", "Client",
            )
        requested_kpi_support = [name for name in measure_names if is_kpi_support_name(name)]
        if requested_kpi_support and parsed_mdx.is_drillthrough:
            return _soap_fault("Native KPI support members do not support drill-through.", "Client")

    kpis = None

    async def native_kpi_catalogue() -> dict[str, tuple[str, str]]:
        nonlocal kpis
        if kpis is None:
            kpis = filter_kpis_for_native_xmla(await _load_model_kpis_cached(
                model_id=model_id, tenant_slug=tenant_slug, jwt_token=jwt_token, project_id=_project_id,
                persona_id=persona_id, deployed_version_id=_exec_dvid,
            ), kpi_surface_measures)
        return {
            name: key for key, name in
            kpi_support_catalogue(kpis, kpi_surface_measures, namespace_measures).items()
        }

    if kpi_functions and not parsed_mdx.is_drillthrough and _mdx_extract_dimensions(
        " ".join(axis.raw_expr for axis in parsed_mdx.axes),
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    ):
        # A grouped KPI call uses the same published property member as the
        # field list. The per-coordinate path below evaluates it with model
        # service filters and preserves the native member and cell identities.
        try:
            support = {key: name for name, key in (await native_kpi_catalogue()).items()}
            edits = []
            for start, end, function, name in kpi_member_function_spans(dax_statement):
                kpi = resolve_kpi_member(kpis, name)
                prop = function[3:].lower()
                member = support.get((str(kpi.get("id")), prop))
                if member:
                    requested_kpi_support.append(member)
                    reference = measure_member_reference(member)
                else:
                    reference = resolve_kpi_property_expr(kpi, function, kpi_surface_measures)
                    if not reference or not reference.startswith("[Measures]."):
                        raise ValueError(f"KPI {prop} for '{name}' is unavailable in this cube.")
                edits.append((start, end, reference))
            requested_kpi_support = list(dict.fromkeys(requested_kpi_support))
            for start, end, reference in reversed(edits):
                dax_statement = dax_statement[:start] + reference + dax_statement[end:]
            parsed_mdx = _parse_mdx_for_execute(dax_statement)
            measure_names = _statement_measure_names(dax_statement, include_bare=True)
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        except Exception as exc:
            logger.warning("Grouped KPI member resolution unavailable: %s", exc)
            return _metadata_unavailable_fault()

    if not _is_dax_statement(dax_statement):
        requested_addresses = {
            name.lower() for name in measure_names
            if is_ordinary_measure_address(name)
        }
        if requested_addresses:
            # The SQL translator resolves case with lower(), preserving spaces.
            # Apply the same identity comparison before removing an ID prefix.
            canonical = {address.lower(): name for name, address in addresses.items()}
            if requested_addresses.difference(canonical):
                return _soap_fault("The ordinary measure is unavailable in this cube.", "Client")
            if any(canonical[address].strip().casefold() in declared for address in requested_addresses):
                return _soap_fault("A calculated member shadows the requested ordinary measure.", "Client")
            if not probe_targets:
                dax_statement = rewrite_ordinary_measure_addresses(dax_statement, canonical)
            if calculation_context is not None:
                calculation_context = rewrite_ordinary_measure_addresses(calculation_context, canonical)
            parsed_mdx = _parse_mdx_for_execute(dax_statement)
            admitted = {canonical[address]: addresses[canonical[address]] for address in requested_addresses}
            _ordinary_measure_addresses.set(admitted)
            wire_names = {
                measure_member_reference(name).lower(): measure_member_reference(address)
                for name, address in admitted.items()
            }
            prior_to_wire = member_name_to_wire

            def member_name_to_wire(name):
                return wire_names.get(name.lower(), prior_to_wire(name) if prior_to_wire else name)

    # Bug-10962: saved sets and the statement's own sets have been written out
    # as their members above. A name still standing alone on an axis is
    # neither; the statement is refused, not answered without it.
    if not _is_dax_statement(dax_statement):
        _unknown_sets = unknown_axis_set_names(
            dax_statement,
            _single_name_references(dimensions_meta, hierarchy_defs, dim_names),
        )
        if _unknown_sets:
            return _unresolved_named_set_fault(_unknown_sets[0])
    try:
        from src.dax.mdx_calc_members import parse_calc_members, resolve_composite_aggregate_members

        axis_calc_members = parse_calc_members(parsed_mdx.with_members)
        composite_groups = [
            calc for calc in axis_calc_members
            if any(len(path) > 1 for path in calc.aggregate_member_keys)
        ]
        if composite_groups:
            flat_levels, hierarchy_levels = _scoped_member_levels(hierarchy_defs)
            aggregate_paths = MemberCanonicalizer(
                dax_statement, hierarchy_levels, execute_members, flat_levels=flat_levels,
            )
            for calc in composite_groups:
                await resolve_composite_aggregate_members(calc, aggregate_paths.coordinates)
        axis_calc_members = _apply_mathematical_routes(dax_statement, axis_calc_members)
    except _NestedExecuteFault as exc:
        return exc.response
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")

    # XMLA Parameters were admitted above and are already threaded through the
    # shared Execute query wrapper; retain the listed-All handling here.

    # Bug-11681: an axis listing a hierarchy's All member with lower members
    # ({All, Country.&[AE]}, or Head over a DrilldownLevel reduced above) is
    # answered as that hierarchy's rollup through the governed Execute path,
    # keeping only the listed members in the order written: the All member is
    # the grand total and each other member its own value, as in SSAS.
    # Bug-11737: only after the statement and its parameters are admitted, so
    # a refused statement reads nothing from the source. The answer re-enters
    # this path with the client's wire statement.
    # Two axes that list different members of one column are answered the same
    # way: each axis has only its own members, and a cell is empty where they do
    # not meet (Bug-19654). One filter on the column cannot tell them apart.
    _crossed_column = None
    if not _is_dax_statement(dax_statement) and calculation_context is None:
        # As in Analysis Services, a hierarchy stands on one axis only (Bug-19662).
        _repeated = hierarchy_on_two_axes(dax_statement)
        if _repeated:
            _wire_name = wire_hierarchy_map(dimensions_meta, hierarchy_defs).get(_repeated, _repeated)
            return _soap_fault(
                f"The hierarchy {_wire_name} is on more than one axis. A hierarchy can be on one axis only.",
                "Client",
            )
        try:
            _crossed_column = _differently_listed_column(
                dax_statement, dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
                calc_members=axis_calc_members,
            )
        except ValueError:
            pass  # The translation below refuses such an axis with its own message.
        if _crossed_column and not both_axes_are_lists(_wire_statement):
            return _soap_fault(
                f"The rows and the columns list different members of '{_crossed_column}'. This is "
                "supported when each axis is only a list of members.",
                "Client",
            )
    if _crossed_column or (
        not _is_dax_statement(dax_statement) and has_all_member_axis_sets(_wire_statement)
    ):
        try:
            _listed_answer = await answer_all_member_axis_sets(
                _wire_statement,
                _governed_statement_executor(
                    method_el, tenant_slug, jwt_token, session_id,
                    calculation_context=_wire_statement, defer_non_empty=True,
                    # A cut-off answer cannot tell a member without data.
                    incomplete_result_message="A set of several levels requires complete member results.",
                ),
                every_list=bool(_crossed_column),
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.info(
                "[XMLA-EXEC] stmt=%r -> listed All member set refused: %s",
                _wire_statement, exc,
            )
            return _soap_fault(str(exc), "Client")
        logger.info(
            "[XMLA-EXEC] stmt=%r -> All member with listed members answered from the rollup",
            _wire_statement[:2000],
        )
        return _soap_response(
            f'<tns:ExecuteResponse>{_listed_answer}</tns:ExecuteResponse>',
            session_id=session_id,
        )

    if parsed_mdx.is_drillthrough:
        # Bug-8048: DRILLTHROUGH pagination is an OPT-IN Tessallite extension.
        # A client that wants stable pages sends the ``DrillthroughCursor``
        # Execute property — empty on the first page, then the token from the
        # previous response. Only such a client gets the continuation element
        # back, so Excel/Power BI (which never send the property) see a byte-
        # identical ExecuteResponse and no unknown sibling element that a
        # strict MSOLAP parser could reject.
        wants_cursor = _DRILLTHROUGH_CURSOR_PROPERTY in properties
        cursor = properties.get(_DRILLTHROUGH_CURSOR_PROPERTY) or None
        try:
            drill = await handle_drillthrough(
                parsed=parsed_mdx,
                tenant_slug=tenant_slug,
                jwt_token=jwt_token,
                measures_meta=measures_meta,
                dimensions_meta=dimensions_meta,
                hierarchy_defs=hierarchy_defs,
                persona_id=persona_id,
                cursor=cursor,
                session_vars=_param_session_vars,
                execute_members=execute_members,
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            logger.warning("DRILLTHROUGH failed: %s", exc)
            return _soap_fault(str(exc), "Client")
        except (QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
            # Bug-7769: same resource-limit fault as the Execute query path.
            logger.warning("Bug-7745: gateway resource limit (drill): %s", exc)
            return _soap_fault(str(exc), "Client")
        except Exception as exc:
            return _xmla_request_error(exc)

        messages_xml = _messages_xml(drill.warnings)

        # The token is opaque: the client echoes it back verbatim as the next
        # request's ``DrillthroughCursor`` property. Absent element == no more
        # pages.
        cursor_xml = ""
        if wants_cursor and drill.next_cursor:
            cursor_xml = (
                f"<tns:{_DRILLTHROUGH_CURSOR_PROPERTY}>"
                f"{_escape_xml(drill.next_cursor)}"
                f"</tns:{_DRILLTHROUGH_CURSOR_PROPERTY}>"
            )

        return _soap_response(
            f'<tns:ExecuteResponse>'
            f'{_with_root_messages(drill.xml_body, messages_xml)}{cursor_xml}'
            f'</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Bug-10154: Excel's CUBE functions validate every member with a probe
    # (``WITH MEMBER [Measures].[XL_SD0] AS 'strtomember("<member>").UniqueName'
    # ... SELECT {XL_SD0..2} ON 0 FROM [cube]``). Verify data members with a
    # member-only Execute in the same cube and security context. Measures and
    # All members resolve from the catalogue.
    _metadata_references = [
        calc.meta_member_uname for calc in axis_calc_members if calc.calc_type == "member_metadata"
    ]
    verified_members = {}
    if _metadata_references:
        from_start, from_end = parsed_mdx.from_clause_span
        try:
            flat_member_levels, member_levels = _scoped_member_levels(hierarchy_defs)
            verified_members = await load_member_metadata(
                _metadata_references, dax_statement[from_start:from_end],
                execute_members,
                cube_from_clause=member_domain_from_clause(parsed_mdx),
                hierarchy_levels=member_levels, flat_levels=flat_member_levels,
            )
        except _NestedExecuteFault as exc:
            return exc.response
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
    if (
        not _is_dax_statement(dax_statement)
        and not _mdx_where_expr(dax_statement).strip()
        and not re.search(
            r"\bFROM\s*\(", _mdx_statement_body(dax_statement), re.IGNORECASE,
        )
    ):
        _probe_axes = (
            _mdx_axis_expr(dax_statement, 0) + " " + _mdx_axis_expr(dax_statement, 1)
        )
        _probe_declared = _mdx_declared_calc_measures(dax_statement)
        _probe_refs = _mdx_measure_refs_any_form(_probe_axes)
        # Bug-9883: a COUNT(<set>) member reduced above is now a number, e.g.
        # Excel's CUBESET probe; it too needs no fact query.
        _constant_probe = _is_constant_calc_probe(
            _probe_declared, _probe_refs, parsed_statement=parsed_mdx,
        )
        if (
            _constant_probe
            or probe_targets
        ) and not _mdx_extract_dimensions(
            _probe_axes,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        ):
            logger.info(
                "[XMLA-EXEC] stmt=%r -> answering member metadata probe",
                dax_statement[:2000],
            )
            try:
                support = {}
                if requested_kpi_support or any(
                    not target.startswith("[") and target.casefold().endswith((" value", " goal", " status", " trend"))
                    for target in probe_targets
                ):
                    try:
                        support.update(await native_kpi_catalogue())
                    except Exception as exc:
                        logger.warning("KPI metadata probe catalogue unavailable: %s", exc)
                        return _metadata_unavailable_fault()
                xml_body = build_real_execute_response(
                    mdx=dax_statement,
                    catalog=response_cube or catalog or tenant_slug,
                    columns=[],
                    # One carrier row for the constant cells; the metadata
                    # evaluator creates its own.
                    rows=[{}] if _constant_probe else [],
                    measures_meta=kpi_surface_measures + kpi_support_measures(
                        kpis or [], support, kpi_surface_measures,
                    ),
                    dimensions_meta=dimensions_meta,
                    axis_format=properties.get("AxisFormat", ""),
                    client_app_name=properties.get("SspropInitAppName", ""),
                    hierarchy_defs=hierarchy_defs,
                    last_data_update=await _cube_last_data_update(
                        model_id, tenant_slug, jwt_token,
                    ),
                    last_deployed_at=await _cube_last_deployed_at(
                        model_id, tenant_slug, jwt_token,
                    ),
                    include_hidden_metadata=is_technical_view,
                    member_name_to_wire=member_name_to_wire,
                    verified_members=verified_members,
                )
            except ValueError as exc:
                logger.warning("Execute response build failed: %s", exc)
                return _soap_fault(str(exc), "Client")
            return _soap_response(
                f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
                session_id=session_id,
            )

    # Phase 5 of the semantic-layer plan: intercept MDX that only touches
    # the synthetic Info measures so the executor can return the real
    # trust values without going through the SQL router. If the user
    # dragged `[Measures].[_info_last_refreshed]` onto a pivot we don't
    # want to hand a meaningless SELECT to the query router — we want
    # the actual timestamp surfaced in a single-cell result.
    # Owner's manual review 2026-09-04: an info measure (last refreshed,
    # source system, owner) is one model-wide value, like a KPI goal or
    # status. With a dimension on an axis the info-only path answered one
    # cell against no members and Excel showed nothing, silently. Refuse the
    # breakdown with the same message shape as the KPI members instead.
    _info_in_statement = _referenced_info_measures(dax_statement)
    if _info_in_statement and not _is_dax_statement(dax_statement):
        _info_axis_dims = _mdx_extract_dimensions(
            _mdx_axis_expr(dax_statement, 0) + " " + _mdx_axis_expr(dax_statement, 1),
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if _info_axis_dims:
            _rep = _info_in_statement[0]
            logger.info(
                "Execute refused: info measure %r requested with a dimension "
                "breakdown on %s", _rep, sorted(_info_axis_dims),
            )
            return _soap_fault(
                f"Info measure '{_rep}' was requested with a dimension "
                "breakdown. Model information (last refreshed, source system, "
                "owner) is one value for the whole model, so query it without a "
                "dimension breakdown.",
                "Client",
            )

    info_measure_values = await _maybe_resolve_info_measures(
        dax_statement, model_id, tenant_slug, jwt_token
    )
    if info_measure_values is not None:
        columns, rows = info_measure_values
        catalog_name = catalog or tenant_slug
        try:
            xml_body = build_real_execute_response(
                mdx=dax_statement,
                catalog=response_cube or catalog_name,
                columns=columns,
                rows=rows,
                measures_meta=measures_meta + _build_trust_info_measures(),
                dimensions_meta=dimensions_meta,
                axis_format=properties.get("AxisFormat", ""),
                client_app_name=properties.get("SspropInitAppName", ""),
                include_hidden_metadata=is_technical_view,
                member_name_to_wire=member_name_to_wire,
                verified_members=verified_members,
            )
        except ValueError as exc:
            logger.warning("Execute response build failed: %s", exc)
            return _soap_fault(str(exc), "Client")
        return _soap_response(
            f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Bug-3657: intercept KPI member functions (KPIValue/KPIGoal/KPIStatus/
    # KPITrend) before the normal MDX→SQL translation. They resolve to the
    # KPI's published value/goal/status/trend rather than falling through to a
    # default measure and faulting. Returns None when no KPI function is present.
    try:
        kpi_cell = await _maybe_resolve_kpi_members(
            statement=dax_statement,
            model_id=model_id,
            project_id=_project_id,
            tenant_slug=tenant_slug,
            jwt_token=jwt_token,
            measures_meta=kpi_surface_measures,
            dimensions_meta=dimensions_meta,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
            dim_names=dim_names,
            model_slug=model_slug,
            persona_id=persona_id,
            is_technical_view=is_technical_view,
            session_vars=_param_session_vars,
        )
    except ValueError as exc:
        logger.warning("KPI member resolution failed: %s", exc)
        return _soap_fault(str(exc), "Client")
    except Exception as exc:
        return _xmla_request_error(exc)
    if kpi_cell is not None:
        columns, rows, kpi_measures = kpi_cell
        catalog_name = catalog or tenant_slug
        try:
            evaluated_kpi_aliases = _project_kpi_calculation_aliases(
                axis_calc_members, columns, rows, kpi_measures,
            )
            xml_body = build_real_execute_response(
                mdx=dax_statement,
                catalog=response_cube or catalog_name,
                columns=columns,
                rows=rows,
                measures_meta=measures_meta + kpi_measures,
                dimensions_meta=dimensions_meta,
                axis_format=properties.get("AxisFormat", ""),
                client_app_name=properties.get("SspropInitAppName", ""),
                include_hidden_metadata=is_technical_view,
                member_name_to_wire=member_name_to_wire,
                verified_members=verified_members,
                calculated_members=axis_calc_members,
                evaluated_calculation_names=evaluated_kpi_aliases,
            )
        except ValueError as exc:
            logger.warning("Execute response build failed: %s", exc)
            return _soap_fault(str(exc), "Client")
        return _soap_response(
            f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
            session_id=session_id,
        )

    # Detect if this MDX requests hierarchy subtotals (.MEMBERS on a hierarchy)
    # before SQL generation so the detail query includes all hierarchy dims.
    from src.dax.subtotal_engine import (
        detect_subtotal_hierarchies as _detect_subtotals,
        detect_flat_attribute_rollups as _detect_attribute_rollups,
        rewrite_flat_drilldown_targets,
        detect_drilldown_hierarchy_rollups as _detect_drilldown_hierarchy_rollups,
        rewrite_drilldown_level_hierarchy_all as _rewrite_drilldown_hierarchy_all,
        rewrite_hierarchy_member_children as _rewrite_hierarchy_member_children,
        order_children_by_parent,
        selected_total_reference as _selected_total_reference,
        strip_all_level_sets as _strip_all_level_sets,
        build_subtotal_queries as _build_subtotal_queries,
        merge_grain_results as _merge_grain_results,
        add_missing_totals as _add_missing_totals,
        build_multi_subtotal_queries as _build_multi_subtotal_queries,
        merge_multi_hierarchy_results as _merge_multi_hierarchy_results,
        uncovered_axis_dimensions as _uncovered_axis_dimensions,
        detect_level_set_hierarchies as _detect_level_set_hierarchies,
        rollups_in_written_order as _rollups_in_written_order,
        detect_flat_member_set_rollups as _detect_flat_member_set_rollups,
        detect_drilldown_member_plans as _detect_drilldown_member_plans,
        apply_drilldown_member_plan as _apply_drilldown_member_plan,
        drilldown_member_rollups as _drilldown_member_rollups,
        without_planned_drills as _without_planned_drills,
        refuse_unplanned_drills as _refuse_unplanned_drills,
        _resolve_drilldown_member_hierarchy,
        refuse_unexpanded_hierarchy as _refuse_unexpanded_hierarchy,
        drilldown_chains as _drilldown_chains,
        hierarchy_drilldown_rollup as _hierarchy_drilldown_rollup,
        apply_hierarchy_drilldown_members as _apply_hierarchy_drilldown_members,
        GrainResult as _GrainResult,
        GrainQuery as _GrainQuery,
        grain_query_without_measures as _grain_query_without_measures,
        build_lattice_query as _build_lattice_query,
        detail_lattice_query as _detail_lattice_query,
        split_lattice_results as _split_lattice_results,
        normalize_grain_caption_columns as _normalize_grain_caption_columns,
        LatticeUnavailable,
    )
    col_expr = _mdx_axis_expr(dax_statement, 0)
    row_expr = _mdx_axis_expr(dax_statement, 1)
    _standalone_attribute_names = {
        str(d.get("name") or "")
        for d in build_cube_dimensions(dimensions_meta, hierarchy_defs)
        if d.get("name") and is_standalone_attribute(d)
    }
    # Bug-9940: a flat time field has its own time-typed catalogue node, so it
    # is deliberately absent from the standalone-attribute set above. On the
    # Execute axis it is still a single self-named attribute, and Excel's
    # DrilldownLevel(All) request needs the same subtotal registration as any
    # other flat field. Keep real calendar hierarchies on the hierarchy path.
    _flat_rollup_names = _flat_rollup_attribute_names(
        dimensions_meta, hierarchy_defs,
    )
    try:
        _rewritten = rewrite_flat_drilldown_targets(dax_statement, _flat_rollup_names)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    if _rewritten != dax_statement:
        dax_statement = _rewritten
        col_expr = _mdx_axis_expr(dax_statement, 0)
        row_expr = _mdx_axis_expr(dax_statement, 1)
    # Bug-9764: detect hierarchy DrilldownLevel-on-All from the pre-rewrite axis,
    # then rewrite to an explicit level-1 .Members reference before SQL translation
    # so the shared All->leaf resolver is never consulted for this shape.
    _drilldown_hierarchy_rollups = _detect_drilldown_hierarchy_rollups(
        col_expr,
        row_expr,
        hierarchy_defs,
        hierarchy_level_dim_map,
        _standalone_attribute_names,
    )
    # Bug-11663: rollup detection skips a set a function restricts, yet the
    # rewrite below still collapses its DrilldownLevel chain to the deepest
    # level, losing the All and ancestor members the function must see.
    for _axis_text in (col_expr, row_expr):
        _collapsed = _rollup_collapsing_call(
            _axis_text, lambda text: _rewrite_drilldown_hierarchy_all(
                text, hierarchy_defs, hierarchy_level_dim_map,
                _standalone_attribute_names,
            ) != text,
        )
        if _collapsed:
            return _soap_fault(
                f"Unsupported {_collapsed}() over a DrilldownLevel expansion on an "
                "axis: it would be evaluated over the deepest level only, so the "
                "expanded set's grain differs from the query's result grain and "
                "its All and ancestor members would be lost.",
                "Client",
            )
    # Bug-19630: such an axis plans no totals either, so a total named in the
    # set would be dropped, or other members returned in its place.
    for _axis_number, _axis_text in enumerate((col_expr, row_expr)):
        _total = _selected_total_reference(_axis_text)
        if _total is None:
            continue
        # The message repeats the client's own spelling where the axis has it.
        _written_axis = _mdx_axis_expr(_wire_statement, _axis_number)
        _written = _selected_total_reference(_written_axis)
        if _written is not None:
            _axis_text, _total = _written_axis, _written
        _owner = _axis_text[_total.start:_total.segments[1].end]
        _hier_name = _total.segments[1].text.strip()
        _level_name = next(
            (h["levels"][-1]["name"] for h in hierarchy_defs or []
             if str(h.get("name") or "").casefold() == _hier_name.casefold() and h.get("levels")),
            _hier_name,
        )
        return _soap_fault(
            f"{_axis_text[_total.start:_total.end]} is a total and cannot be combined "
            "with a filtered or ranked set on the same axis. Name one level, for example "
            f"{_owner}.[{_escape_mdx_bracket_name(_level_name)}].Members, and ask for the "
            "total in a separate statement.",
            "Client",
        )
    _member_drill_chains = _drilldown_chains(
        (col_expr, row_expr), hierarchy_defs, hierarchy_level_dim_map,
        _standalone_attribute_names,
    )
    _rewritten = _rewrite_drilldown_hierarchy_all(
        dax_statement,
        hierarchy_defs,
        hierarchy_level_dim_map,
        _standalone_attribute_names,
    )
    if _rewritten != dax_statement:
        dax_statement = _rewritten
        col_expr = _mdx_axis_expr(dax_statement, 0)
        row_expr = _mdx_axis_expr(dax_statement, 1)
    # Bug-10925: ``<member>.Children`` on a defined hierarchy (Excel's report
    # filter browse) is the next level's members under that member. Rewritten
    # to that level set, inside a subselect on the parent, before translation.
    _children_parent_order: dict[tuple[str, ...], list[str]] = {}
    dax_statement, _children_level_sets = _rewrite_hierarchy_member_children(
        dax_statement, hierarchy_defs, hierarchy_level_dim_map,
        _standalone_attribute_names, parent_order=_children_parent_order,
    )
    if _children_level_sets:
        col_expr = _mdx_axis_expr(dax_statement, 0)
        row_expr = _mdx_axis_expr(dax_statement, 1)
        # The parent restricts both axes, so a member that the other axis lists
        # on the parent's column cannot be shown beside it (Bug-19661).
        _maps = {"hierarchy_level_dim_map": hierarchy_level_dim_map,
                 "hierarchy_default_dim_map": hierarchy_default_dim_map}
        _parents = _mdx_extract_subselect_filters(dax_statement, dim_names, **_maps)
        for _expr in (col_expr, row_expr):
            for _dim, _keys in _mdx_extract_axis_member_filters(_expr, dim_names, calc_members=axis_calc_members, **_maps).items():
                if _dim != _CORRELATED_FILTER_KEY and _dim in _parents and (
                    set(map(member_key_identity, _keys)) - set(map(member_key_identity, _parents[_dim]))
                ):
                    return _soap_fault(
                        f"One axis lists the children of a member of '{_dim}' and the other axis lists other "
                        f"members of '{_dim}'. This is not supported. Write each axis as one list of member names instead.",
                        "Client",
                    )
    # Bug-9873: Excel's expand (+) on a member of a placed hierarchy is the
    # two-argument DrilldownMember on the same hierarchy. Resolve it to the
    # deepest level's .Members, register the level chain with the base set's
    # All grain, and remember which members are expanded for the post-merge filter.
    try:
        _rewritten, _member_drills = _resolve_drilldown_member_hierarchy(
            dax_statement, hierarchy_defs, hierarchy_level_dim_map,
            _standalone_attribute_names,
        )
        for _axis_number in (0, 1):
            _refuse_unexpanded_hierarchy(
                _mdx_axis_expr(_rewritten, _axis_number), hierarchy_defs, hierarchy_level_dim_map,
                _standalone_attribute_names,
            )
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")
    if _rewritten != dax_statement:
        dax_statement = _rewritten
        col_expr = _mdx_axis_expr(dax_statement, 0)
        row_expr = _mdx_axis_expr(dax_statement, 1)
        for _hkey, _drill in _member_drills.items():
            _bracket = f"[{_drill.dim_part}].[{_drill.hier_part}]".lower()
            _axis = 0 if _bracket in col_expr.lower() else 1
            _rollup = _hierarchy_drilldown_rollup(
                _drill, _axis, chain=_member_drill_chains.get(_hkey),
            )
            _drilldown_hierarchy_rollups = [
                h for h in _drilldown_hierarchy_rollups
                if h.hierarchy_name.lower() != _rollup.hierarchy_name.lower()
            ] + [_rollup]
    # Bug-9776: an ``[H].[(All)].Members`` set is the single All member, so it
    # is neither grouped nor a rollup request. From here on the axis texts that
    # drive dimension and rollup detection omit it; the statement itself is
    # unchanged, so the response still names the All member.
    col_expr = _strip_all_level_sets(col_expr)
    row_expr = _strip_all_level_sets(row_expr)
    subtotal_hierarchies = _detect_subtotals(
        col_expr, row_expr, hierarchy_defs, hierarchy_level_dim_map,
    )
    # A filtered or ranked axis plans no rollups, so every level above the
    # lowest would go missing and equal names under different parents would be
    # added together. Refuse the set instead of answering part of it.
    for _restricted in _detect_subtotals(
        col_expr, row_expr, hierarchy_defs, hierarchy_level_dim_map, restricted=True,
    ):
        if len(_restricted.levels) > 1:
            _leaf = f"{_restricted.mdx_unique_name}.[{_escape_mdx_bracket_name(_restricted.levels[-1].name)}]"
            return _soap_fault(
                f"{_restricted.mdx_unique_name}.Members covers every level of the hierarchy and "
                "cannot be combined with a filtered or ranked set on the same axis. "
                f"Name one level, for example {_leaf}.Members.",
                "Client",
            )
    if _drilldown_hierarchy_rollups:
        _have = {h.hierarchy_name.lower() for h in subtotal_hierarchies}
        subtotal_hierarchies = subtotal_hierarchies + [
            h for h in _drilldown_hierarchy_rollups
            if h.hierarchy_name.lower() not in _have
        ]
    # Bug-9766 (flat-attribute scope): a SEPARATE detection pass and result
    # list from subtotal_hierarchies above -- see detect_flat_attribute_
    # rollups's docstring. subtotal_hierarchies itself stays hierarchy-only
    # everywhere it already feeds LAST_NON_EMPTY gating below; only the
    # grain-query/merge block further down combines it with
    # attribute_rollups (as all_rollups) to actually compute the requested
    # subtotal/grand-total VALUES for a flat attribute dimension.
    # Each planned drill has its own rollups; the detector reads what is beside it.
    drilldown_plans = _detect_drilldown_member_plans(col_expr, row_expr, _flat_rollup_names)
    _undrilled_axes = tuple(
        _without_planned_drills(expression, axis, drilldown_plans)
        for axis, expression in enumerate((col_expr, row_expr))
    )
    attribute_rollups = _detect_attribute_rollups(*_undrilled_axes, _flat_rollup_names)

    # Bug-9783: Excel's PivotTable expand/collapse. `DrilldownMember(base,
    # targets, [hier])` asks for a MIXED GRAIN -- a rollup row for every outer
    # member, plus detail rows for the DRILLED ones only. The inner hierarchy
    # therefore joins the ordinary rollup path below (nothing about grain query
    # generation or merging changes), and each plan is applied as a post-merge
    # filter that drops the detail rows of members that are not drilled.
    #
    # It only ADDS a rollup, so a shape the detector does not recognise leaves
    # every existing path exactly as it was.
    if drilldown_plans:
        _have = {r.mdx_dim_name.lower() for r in attribute_rollups}
        _have |= {r.mdx_dim_name.lower() for r in subtotal_hierarchies}
        attribute_rollups = attribute_rollups + [
            r for r in _drilldown_member_rollups(drilldown_plans)
            if r.mdx_dim_name.lower() not in _have
        ]

    # Bug-9891: a hierarchy LEVEL set (``[Geography].[Geography].[City].Members``,
    # Excel's shape for a hierarchy expanded to one grain) sharing the query
    # with rollups. No detector above claims it, so the coverage guard below
    # used to drop every rollup for it and the other axis lost all of its
    # subtotals. Register it leaf-only: covered, ancestor columns fetched,
    # no grain of its own served. Only when rollups exist -- alone, the
    # plain path already renders a level set correctly -- or when the level
    # set stands for a member's children (Bug-10925): each child is then named
    # by its full ancestor path and parented on the member that was asked for.
    _beside_rollups = bool(
        subtotal_hierarchies or attribute_rollups or _children_level_sets
    )
    _level_sets = _detect_level_set_hierarchies(
        col_expr, row_expr, hierarchy_defs, hierarchy_level_dim_map,
        registered={h.hierarchy_name for h in subtotal_hierarchies},
    )
    from src.dax.mdx_execute import plain_crossjoin_hierarchies

    _plain_domain_statement = _parse_mdx_without_comments(dax_statement)
    # Plain CrossJoin's complete-member owner already retains ancestors.
    # Keep selected/subcube and actual subtotal queries with their grain owner.
    # Bug-11140: that owner declines a NON EMPTY axis, so such an axis keeps
    # its registration below and its members stay in hierarchy order.
    _non_empty_axes = {
        0 if definition.axis_name.upper() in ("COLUMNS", "0") else 1
        for definition in _plain_domain_statement.axes
        if definition.non_empty and definition.axis_name.upper() in ("COLUMNS", "0", "ROWS", "1")
    }
    _full_domain_axes = {
        axis for axis, expression in ((0, col_expr), (1, row_expr))
        if axis not in _non_empty_axes and plain_crossjoin_hierarchies(expression)
    } if not _plain_domain_statement.where_text and not _plain_domain_statement.contains_subselect else set()
    # Bug-10961: a level below the first one, listed on its own, is registered
    # too, so each member is named by its ancestor keys and parented on its
    # real parent, as on every other path. A first-level set on its own needs
    # no ancestor and keeps the plain path. Members of one level listed by key
    # are that level too, whichever level it is.
    # A field on either axis is registered with them for the same reason;
    # uncovered, it makes the guard drop the level set too, and equal keys
    # under different parents were added together (Bug-19633).
    # Bug-9902: the same class in its flat-attribute spelling. A standalone
    # attribute's bare ``.Members`` set (Excel's shape for a field with
    # subtotals off) is claimed by no detector when the rollup sits on the
    # OTHER axis, and never in the grouped ``[a].[a].[a].Members`` wire
    # spelling -- so the guard below dropped every rollup in the query.
    # Register it leaf-only for the same reason: covered, no grain of its
    # own. Only when rollups exist; alone, the plain path is correct.
    def _field_sets(include_restricted: bool = False) -> list:
        return _detect_flat_member_set_rollups(
            *_undrilled_axes, _flat_rollup_names,
            registered=(
                {r.mdx_dim_name for r in attribute_rollups}
                | {h.mdx_dim_name for h in subtotal_hierarchies + _level_sets}
            ),
            include_restricted=include_restricted,
        )

    # The plain path keeps one position per column, so of two sets that share a
    # column it lost one without a message, also one inside TopCount or Filter
    # (Bug-19651).
    _set_columns = [
        level.dim_name
        for h in subtotal_hierarchies + attribute_rollups + _level_sets + _field_sets(include_restricted=True)
        for level in h.levels
    ]
    _shared_column = len(set(_set_columns)) < len(_set_columns)
    _beside_rollups = _beside_rollups or _shared_column or any(
        len(h.levels) > 1 and (h.named_members or h.axis not in _full_domain_axes)
        for h in _level_sets
    )
    if _beside_rollups:
        # Once any selected level needs its ancestor projection, retain all
        # detected levels. Dropping a first-level sibling breaks coverage and
        # sends the entire query back through a path that loses those parents.
        subtotal_hierarchies = subtotal_hierarchies + _level_sets
        attribute_rollups = attribute_rollups + _field_sets(include_restricted=_shared_column)

    # ---- Bug-9785: COVERAGE GUARD -------------------------------------------
    # The rollup set must name EVERY dimension the axis will group by. Grain
    # queries GROUP BY only the rollup dimensions and the merge keys rows on
    # them, so a rollup covering a SUBSET silently drops the uncovered
    # dimension's column -- and the axis is then emitted with that hierarchy
    # MISSING from AxisInfo while its tuples still reference it. Excel does not
    # degrade on that: it CRASHES. Verified live -- a Calendar or a flat time
    # dimension CrossJoined with a flat attribute produced an Axis1 declaring
    # one hierarchy against 1836-2203 tuples, and Excel died on it.
    #
    # This is the THIRD occurrence of the same invariant (Bug-9777 dropped a
    # CrossJoin sibling, Bug-9783 dropped the outer dimension), so it is now
    # enforced STRUCTURALLY here rather than relied upon at each detection site.
    # The detectors only recognise standalone ATTRIBUTES by design; a time
    # dimension or a user hierarchy on the same axis can therefore never be
    # covered by them, which is exactly the case that crashed.
    #
    # Failing SAFE means dropping the rollups, not the query: the plain path
    # emits every hierarchy correctly and merely lacks the All/subtotal rows.
    # A missing subtotal row is a display gap; a malformed axis takes Excel down.
    # Bug-9862 F6: remember what the client ASKED for before any guard below
    # may drop it. The response validator proves the finished axis covers this
    # lattice; without it, dropping every rollup produces a response that every
    # structural check calls perfect while the user sees blank subtotal rows
    # (Bug-9891 -- 210 leaf tuples served for a 336-tuple request, no error).
    requested_rollups = list(subtotal_hierarchies) + list(attribute_rollups)

    if subtotal_hierarchies or attribute_rollups:
        _axis_dims = set(_mdx_extract_dimensions(
            col_expr + " " + row_expr,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        ))
        _uncovered = _uncovered_axis_dimensions(
            _axis_dims, subtotal_hierarchies + attribute_rollups,
        )
        if _uncovered:
            logger.info(
                "[XMLA-ROLLUP-COVERAGE] dropping rollups: axis dims %s are not "
                "covered -- emitting the plain axis instead of one missing a "
                "hierarchy",
                sorted(_uncovered),
            )
            subtotal_hierarchies = []
            attribute_rollups = []
            drilldown_plans = []
    try:
        _refuse_unplanned_drills((col_expr, row_expr), drilldown_plans)
    except ValueError as exc:
        return _soap_fault(str(exc), "Client")

    # The governed catalogue owns native support identities. A reserved
    # reference can never fall through to ordinary model measure translation.
    kpi_goal_consts: dict[str, str] = {}
    evaluated_kpi_cells: dict[str, Any] = {}
    evaluated_members: dict[str, tuple[str, str]] = {}
    kpi_axis_dimensions: list[str] = []
    kpi_filters: list[dict[str, Any]] = []
    native_support_measures = []

    async def evaluate_native_cells(filters: list[dict[str, Any]]) -> dict[str, Any]:
        cells = {}
        pending = {}
        for name, (kpi_id, prop) in evaluated_members.items():
            fixed = _fixed_kpi_status(kpis_by_id[kpi_id]) if prop == "status" else None
            if fixed is None:
                pending[name] = (kpi_id, prop)
            else:
                cells[name] = fixed
        kpi_ids = list(dict.fromkeys(kpi_id for kpi_id, _ in pending.values()))
        if not kpi_ids:
            return cells
        scope = {
            "model_id": model_id, "project_id": _project_id,
            "tenant_slug": tenant_slug, "jwt_token": jwt_token,
            "persona_id": persona_id, "session_vars": _param_session_vars,
        }
        if filters:
            results = await evaluate_kpi_batch(kpi_ids, filters=filters, **scope)
        else:
            results = {
                kpi_id: await evaluate_kpi_governed(kpi_id=kpi_id, **scope)
                for kpi_id in kpi_ids
            }

        for name, (kpi_id, prop) in pending.items():
            if kpi_id not in results:
                raise RuntimeError(f"Native KPI member '{name}' was missing from governed evaluation.")
            result = results[kpi_id]
            require_kpi_evaluation(result, kpis_by_id[kpi_id]["name"])
            cells[name] = kpi_property_value(result, prop)
        return cells

    if requested_kpi_support:
        axis_text = col_expr + " " + row_expr
        cell_refs = {
            name.casefold() for name in _sql_measure_set(
                dax_statement, axis_text + " " + _mdx_where_expr(dax_statement),
            )
        }
        if any(name.strip().casefold() not in cell_refs for name in requested_kpi_support):
            return _soap_fault(
                "Native KPI support members must be requested as result cells.", "Client",
            )

        try:
            catalogue = await native_kpi_catalogue()
            by_name = {
                name.casefold(): (name, key)
                for name, key in catalogue.items()
            }
            requested: dict[str, tuple[str, str]] = {}
            for name in requested_kpi_support:
                member = by_name.get(name.strip().casefold())
                if member is None:
                    raise ValueError(f"Native KPI member '{name}' is unavailable in this cube.")
                canonical_name, key = member
                requested[canonical_name] = key
            kpis_by_id = {str(kpi.get("id")): kpi for kpi in kpis}
            kpi_axis_dimensions = _mdx_extract_dimensions(
                axis_text, dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            native_support_measures = kpi_support_measures(kpis, requested, kpi_surface_measures)
            measures_by_id = {str(m.get("id", "")): m for m in kpi_surface_measures}
            for name, (kpi_id, prop) in requested.items():
                static_goal = (
                    kpi_goal_static_value(kpis_by_id[kpi_id], measures_by_id) if prop == "goal" else ""
                )
                if kpi_axis_dimensions and (static_goal or prop == "trend"):
                    raise ValueError(
                        f"KPI {prop} member '{name}' was requested with a dimension "
                        "breakdown. Query this member without a dimension breakdown."
                    )
                if static_goal:
                    kpi_goal_consts[name] = static_goal
                else:
                    evaluated_members[name] = (kpi_id, prop)

            if evaluated_members:
                kpi_filters = _kpi_report_filters(
                    dax_statement, dimensions_meta, dim_names,
                    hierarchy_level_dim_map=hierarchy_level_dim_map,
                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                )
                if not kpi_axis_dimensions:
                    evaluated_kpi_cells = await evaluate_native_cells(kpi_filters)
                elif session_cube_query or any(
                    calc.dim_name.casefold() not in ("", "measures") for calc in axis_calc_members
                ):
                    raise ValueError("A KPI breakdown requires declared model members on its axes.")
        except ValueError as exc:
            logger.info("Native KPI member resolution refused: %s", exc)
            return _soap_fault(str(exc), "Client")
        except Exception as exc:
            return _xmla_request_error(exc)

    kpi_support_names = kpi_goal_consts.keys() | evaluated_members.keys()

    # Bug-8288 review R2 finding 2+3: when the statement references ONLY constant
    # KPI support members and no axis dimension, every measure
    # has been dropped from SQL resolution -> _mdx_to_sql would expand to ALL model
    # measures (a needless full scan). Short-circuit to a
    # single synthetic grand-total cell — the same pattern as the info-measure and
    # KPI member-function paths — instead of inventing a measure set. This also
    # guarantees the KPI support columns are populated on the single cell
    # even when no real measure (and thus no router row) is present.
    if kpi_goal_consts or evaluated_kpi_cells:
        _const_supports = kpi_support_names
        # Bug-8751 consumer alignment (deep-review R2 finding 6): the FIFTH
        # derivation of the SQL measure set. Using the raw axis extraction here
        # counted a WITH-declared calc member as a real measure, so the
        # short-circuit did not fire and _mdx_to_sql fell through to its
        # all-model-measures expansion — the exact needless full scan (and
        # spurious LNE-grain fault) this block exists to prevent. Same helper as
        # the other four consumers; it already drops the constants.
        _non_const_measures = _sql_measure_set(
            dax_statement,
            col_expr + " " + row_expr + " " + _mdx_where_expr(dax_statement),
            constant_measure_names=_const_supports,
        )
        _consts_only_axis_dims = _mdx_extract_dimensions(
            col_expr + " " + row_expr,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if not _non_const_measures and not _consts_only_axis_dims:
            # Preserve the MDX axis order of the members for the response.
            def _member_pos(_s: str) -> int:
                _m = f"[Measures].[{_escape_mdx_bracket_name(_s)}]"
                _idx = dax_statement.lower().find(_m.lower())
                return _idx if _idx >= 0 else 1 << 30
            _cc_columns = sorted(_const_supports, key=_member_pos)
            _cc_row: dict[str, Any] = {}
            for _s in _cc_columns:
                if _s in evaluated_kpi_cells:
                    _cc_row[_s] = evaluated_kpi_cells[_s]
                else:
                    _cc_row[_s] = kpi_goal_consts[_s]
            _cc_measures = measures_meta + native_support_measures
            try:
                xml_body = build_real_execute_response(
                    mdx=dax_statement,
                    catalog=response_cube or catalog or tenant_slug,
                    columns=_cc_columns,
                    rows=[_cc_row],
                    measures_meta=_cc_measures,
                    dimensions_meta=dimensions_meta,
                    axis_format=properties.get("AxisFormat", ""),
                    client_app_name=properties.get("SspropInitAppName", ""),
                    include_hidden_metadata=is_technical_view,
                    member_name_to_wire=member_name_to_wire,
                    verified_members=verified_members,
                )
            except ValueError as exc:
                logger.warning("Execute response build failed: %s", exc)
                return _soap_fault(str(exc), "Client")
            return _soap_response(
                f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
                session_id=session_id,
            )

    # Translate Execute statement (MDX or DAX) -> SQL for query-router execution.
    _peer_dependencies = {name.casefold() for name in _sql_measure_set(
        dax_statement, col_expr + " " + row_expr + " " + _mdx_where_expr(dax_statement),
        constant_measure_names=kpi_support_names,
        include_calculated=True,
    )}
    axis_calc_members = [calc for calc in axis_calc_members
                         if calc.dim_name.casefold() not in ("", "measures")
                         or calc.name.casefold() in _peer_dependencies]
    needs_relative_context = any(calc.ref_offset_dim and calc.ref_offset for calc in axis_calc_members)
    if not _is_dax_statement(dax_statement):
        # Set reduction resolves formula slicers; hierarchy child expansion
        # adds the parent subcube. Advance the shared scope after both owners
        # have completed the statement, before detail and grain consume it.
        # A filter it cannot apply is refused here, as translation would.
        try:
            report_filters = _mdx_report_filter_scope(
                dax_statement, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
            )
        except ValueError as exc:
            logger.warning(
                "Execute translation failed: %s | stmt=%r", exc, dax_statement[:2000],
            )
            return _soap_fault(str(exc), "Client")
    def _translate_detail(
        undefined: frozenset[str] = frozenset(),
        empty_cells: frozenset[str] = frozenset(),
    ) -> tuple[str, str]:
        # A client's own statement: a measure it displays must have a period
        # of its date on the report. A statement this gateway wrote reads its
        # measures as operands only.
        return _statement_to_sql(
            dax_statement,
            measures_meta,
            dimensions_meta,
            hierarchy_meta=hierarchy_defs,
            model_slug=model_slug,
            subtotal_hierarchies=subtotal_hierarchies,
            constant_measure_names=kpi_support_names,
            calc_members=axis_calc_members,
            relative_context_mode="display" if needs_relative_context else None,
            undefined_measures=undefined,
            empty_cell_measures=empty_cells,
            refuse_displayed_undefined=not nested,
            report_filters=report_filters,
        )

    _calculation_dimensions_meta = dimensions_meta
    _calculation_axis_aliases = _extract_axis_hierarchy_dimension_aliases(
        dax_statement, dim_names=dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )

    # A column of a hierarchy that the report shows only through another field
    # keeps its member when a calculation moves in that hierarchy (Bug-19673).
    foreign_level_dims = _levels_shown_by_other_fields(
        " ".join(_strip_all_level_sets(_mdx_axis_expr(dax_statement, axis)) for axis in (0, 1)),
        _calc_hierarchy_level_dims(dimensions_meta, hierarchy_defs),
        lambda text: _mdx_extract_dimensions(
            text, dim_names=dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        ),
    )
    calculation_level_dims = {
        name: [level for level in levels if level not in foreign_level_dims.get(name.casefold(), ())]
        for name, levels in _calc_hierarchy_level_dims(dimensions_meta, hierarchy_defs).items()
    }

    async def _prepare_calculation_context(frame, *, prepare_peers=True, prepare_requeries=True):
        """Complete one member's inputs at its own coordinate using the same planners."""
        from src.dax.mdx_calc_members import (
            CalculationContext, RUNNING_TOTAL_SEQUENCE_PREFIX, parent_hierarchy_is_at_all,
            _extract_running_total_dim, _sequence_hierarchy_dims,
            resolve_hierarchy_result_dim, calculation_operand_dependencies,
            evaluate_calculation_operand, _check_circular_references,
        )
        from src.dax.mdx_execute import classify_result_columns
        _check_circular_references(frame.members)
        result = frame.result
        rows = result.get("rows", [])
        columns = result.get("columns", [])
        caption_columns = result.get("caption_columns") or {}
        dimensions_meta = frame.result_dimensions_meta if frame.result_dimensions_meta is not None else _calculation_dimensions_meta
        axis_aliases = frame.axis_aliases
        def _axis_dimensions(axis, dimensions):
            expression = _mdx_axis_expr(frame.axis_layout_statement or frame.statement, axis)
            source_dims = _mdx_extract_dimensions(
                expression, dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            # An ancestor is part of a selected level's coordinate, even when
            # only the leaf is written on that axis (repeated City keys).
            declared = {name.casefold(): levels for name, levels
                        in calculation_level_dims.items()}
            for reference in expression_references(expression):
                segments = reference.node.segments
                levels = declared.get(segments[1].text.casefold(), []) if len(segments) > 1 else []
                selected = [index for index, dim in enumerate(levels) if dim in source_dims]
                if selected:
                    source_dims = list(dict.fromkeys([*source_dims, *levels[:max(selected) + 1]]))
            return [dim for dim in dimensions if axis_aliases.get(dim, dim) in source_dims]

        frame.row_axis_dims = _axis_dimensions(1, frame.dim_cols)
        frame.col_axis_dims = _axis_dimensions(0, frame.dim_cols)

        async def _complete_operand(measure, operand_rows, operand_dims, operand_result, coordinates):
            inputs, dependencies = calculation_operand_dependencies(measure, frame.members)
            if any(not isinstance(row, dict) or not set(inputs).issubset(row) for row in operand_rows):
                raise _CalculationContextRefused(f"{measure} calculation inputs are unavailable; no empty cell was inferred.")
            required = set(inputs)
            _calculation_context_rows(operand_result, required, f"{measure} calculation inputs")
            if not dependencies:
                return operand_rows
            parsed_population = parse_mdx_statement(frame.population_statement)
            start, end = parsed_population.with_clause_span
            definitions = frame.population_statement[start:end] + " " if start >= 0 else ""
            axes = [f"[{_escape_mdx_bracket_name(dim)}].[{_escape_mdx_bracket_name(dim)}].Members"
                    for dim in operand_dims]
            axis = axes[0] if axes else ""
            for item in axes[1:]:
                axis = f"CrossJoin({axis}, {item})"
            if not axis:
                relative = next((calc.ref_offset_dim for calc in dependencies if calc.ref_offset_dim), "")
                if relative:
                    escaped = _escape_mdx_bracket_name(relative)
                    axis = f"{{[{escaped}].[{escaped}].[All]}}"
            statement = (definitions + f"SELECT {{[Measures].[{_escape_mdx_bracket_name(measure)}]}} ON 0"
                         + (f", {axis} ON 1 " if axis else " ")
                         + _set_eval_from_clause(frame.population_statement))
            child = CalculationContext(
                measure, dependencies, statement, frame.population_statement,
                {**operand_result, "rows": [dict(row) for row in operand_rows],
                 "columns": list(dict.fromkeys([*operand_result.get("columns", []), *operand_dims]))},
                operand_dims, axis_layout_statement=frame.axis_layout_statement or frame.statement,
                coordinates=dict(coordinates), force_reaggregation=True,
            )
            await _prepare_calculation_context(child)
            return evaluate_calculation_operand(
                measure, dependencies, child.result["rows"], operand_dims, measures_meta,
                hierarchy_level_dims=calculation_level_dims,
                axis_aliases=axis_aliases, **child.evaluator_context(),
            )
        def _calculation_context_rows(context_result, required_columns, label):
            if context_result.get('truncated'):
                raise _CalculationContextRefused(f'{label} requires an uncapped governed set.')
            if any(
                (result.get(key) is None or context_result.get(key) != result.get(key) for key in ('executed_deployed_version_id', 'executed_deploy_epoch')),
            ):
                raise _CalculationContextRefused(f'{label} must use the same executed model deployment.')
            if not required_columns.issubset(context_result.get('columns', [])):
                raise _CalculationContextRefused(f'{label} did not return its declared level and unchanged coordinates.')
            context_rows = context_result.get('rows', [])
            if not isinstance(context_rows, list) or any((not isinstance(row, dict) or not required_columns.issubset(row) for row in context_rows)):
                raise _CalculationContextRefused(f'{label} has an invalid row shape.')
            return context_rows
        if prepare_peers:
            relative_context_sql = None
            level_peer_sqls, level_peer_dims = {}, {}
            for _peer_calc in frame.members or []:
                _relative = bool(_peer_calc.ref_offset_dim and _peer_calc.ref_offset)
                if _peer_calc.calc_type not in ("index", "rank_asc", "rank_desc", "running_total") and not _relative:
                    continue
                if _peer_calc.calc_type == "index":
                    _target = _resolve_hierarchy_dimension_name(
                        dim_name=_peer_calc.index_dimension, hierarchy_name=_peer_calc.index_hierarchy,
                        level_name=_peer_calc.index_level or None, dim_names=dim_names,
                        hierarchy_level_dim_map=hierarchy_level_dim_map,
                        hierarchy_default_dim_map=hierarchy_default_dim_map,
                    )
                    _target_dims = list(hierarchy_level_dim_map.get(_peer_calc.index_hierarchy.casefold(), {}).values())
                    if shown := foreign_level_dims.get(_peer_calc.index_hierarchy.casefold()):
                        raise _UnsupportedReference(
                            f"{_peer_calc.name} averages the members of {_peer_calc.index_hierarchy}, and the report shows its "
                            f"level {', '.join(sorted(shown))} separately. Remove that field from the report."
                        )
                    _context_statement = frame.statement
                else:
                    _target = _extract_running_total_dim(
                        _peer_calc.expression, frame.dim_cols,
                        calculation_level_dims,
                    )
                    if _target is None:
                        continue  # All has a singleton peer population at its own grain.
                    _target_dims = _sequence_hierarchy_dims(
                        _peer_calc.expression, calculation_level_dims,
                    ) or [_target]
                    _context_statement = frame.statement
                    if _relative and len([dim for dim in _target_dims if dim in frame.dim_cols]) < 2:
                        continue  # Flat levels use the existing typed member discovery.
                level_peer_dims[_peer_calc.name] = [dim for dim in _target_dims if dim != _target] + [_target]
                level_peer_sqls[_peer_calc.name], _ = _statement_to_sql(
                    _context_statement, measures_meta, _calculation_dimensions_meta,
                    hierarchy_meta=hierarchy_defs, model_slug=model_slug,
                    subtotal_hierarchies=subtotal_hierarchies if _peer_calc.calc_type != "index" else None,
                    constant_measure_names=kpi_support_names,
                    calc_members=[_peer_calc], relative_context_mode="peers",
                    calculation_coordinates=frame.coordinates, calculation_dimensions=frame.dim_cols,
                )

            scalar_relatives = [calc for calc in frame.members if calc.ref_offset_dim and calc.ref_offset
                                and calc.name not in level_peer_sqls]
            if scalar_relatives:
                relative_context_sql, _ = _statement_to_sql(
                    frame.statement, measures_meta, _calculation_dimensions_meta,
                    hierarchy_meta=hierarchy_defs, model_slug=model_slug,
                    subtotal_hierarchies=subtotal_hierarchies,
                    constant_measure_names=kpi_support_names,
                    calc_members=scalar_relatives, relative_context_mode="peers",
                    calculation_coordinates=frame.coordinates, calculation_dimensions=frame.dim_cols,
                )

            relative_member_sequences: dict[str, tuple[str, list[Any]]] = {}
            relative_peer_rows = None
            level_peer_contexts = {}

            level_member_results = {}
            for _peer_calc in frame.members or []:
                if _peer_calc.name not in level_peer_sqls:
                    continue
                _peer_label = 'Index denominator' if _peer_calc.calc_type == 'index' else f'{_peer_calc.name} peer set'
                _peer_sql = level_peer_sqls[_peer_calc.name]
                _peer_result = result if _peer_sql == result.get("calculation_sql") else await _execute_query(
                    model_id=model_id,
                    sql=_peer_sql,
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    protocol=protocol,
                    include_hidden=is_technical_view,
                    persona_id=persona_id,
                    caption_dimensions=_caption_dims or None,
                )
                _peer_dims = level_peer_dims[_peer_calc.name]
                _peer_dimension = _peer_dims[-1]
                _unchanged = [column for column in columns if column in dim_names and column not in _peer_dims]
                _required_peer_columns = set(
                    _unchanged + [_peer_dimension] + [dim for dim in _peer_dims if dim in columns] + calculation_operand_dependencies(_peer_calc.base_measure, frame.members)[0],
                )
                _peer_rows = _calculation_context_rows(_peer_result, _required_peer_columns, _peer_label)
                if _peer_calc.calc_type != 'index':
                    _identity_dims = [dim for dim in _peer_dims if dim in _required_peer_columns]
                    _member_sets = [f'[{_escape_mdx_bracket_name(dim)}].[{_escape_mdx_bracket_name(dim)}].Members' for dim in _identity_dims]
                    _member_axis = _member_sets[0]
                    for _member_set in _member_sets[1:]:
                        _member_axis = f'CrossJoin({_member_axis}, {_member_set})'
                    _member_statement = f'SELECT {{{_member_axis}}} ON 0 ' + _set_eval_from_clause(_cube_context_statement(frame.population_statement))
                    _member_sql, _member_protocol = _statement_to_sql(
                        _member_statement,
                        measures_meta,
                        dimensions_meta,
                        hierarchy_meta=hierarchy_defs,
                        model_slug=model_slug,
                    )
                    _member_cap = _get_settings().MEMBER_DISCOVERY_LIMIT
                    if _member_sql not in level_member_results:
                        level_member_results[_member_sql] = await _execute_query(
                            model_id=model_id,
                            sql=f'{_member_sql} LIMIT {_member_cap + 1}',
                            tenant_slug=tenant_slug,
                            jwt_token=jwt_token,
                            protocol=_member_protocol,
                            include_hidden=is_technical_view,
                            persona_id=persona_id,
                            caption_dimensions=[_peer_dimension],
                        )
                    _members = level_member_results[_member_sql]
                    _member_rows = _members.get('rows')
                    if _members.get('truncated') or not isinstance(_member_rows, list) or len(_member_rows) > _member_cap or (not set(_identity_dims).issubset(_members.get('columns', []))) or any((not isinstance(row, dict) or not set(_identity_dims).issubset(row) for row in _member_rows)) or any(
                        (_members.get(key) != result.get(key) for key in ('executed_deployed_version_id', 'executed_deploy_epoch')),
                    ):
                        raise _CalculationContextRefused(
                            f'{_peer_label} requires a complete member domain from the same executed model deployment.',
                        )
                    _partitions = {tuple((row.get(dim) for dim in _unchanged)): {dim: row.get(dim) for dim in _unchanged} for row in [*rows, *_peer_rows]}
                    if not _unchanged:
                        _partitions = {(): {}}
                    if len(_partitions) * len(_member_rows) > _member_cap:
                        raise _CalculationContextRefused(f'{_peer_label} exceeds MEMBER_DISCOVERY_LIMIT for its complete peer context.')
                    _member_keys = {tuple((row[dim] for dim in _identity_dims)) for row in _member_rows}
                    if _peer_calc.ref_offset_dim:
                        # Navigation consumes the same typed keys as the peer
                        # cells. Decode only this raw Execute transport, before
                        # carrying its coordinates into the calculation frame.
                        _sequence_rows = normalize_declared_member_rows(
                            _identity_dims, _member_rows, dimensions_meta,
                        )
                        relative_member_sequences[_peer_calc.ref_offset_dim] = (
                            _peer_dimension,
                            ([{dim: row[dim] for dim in _identity_dims} for row in _sequence_rows]
                             if len(_identity_dims) > 1 else
                             [row[_identity_dims[0]] for row in _sequence_rows]),
                        )
                    if any((tuple((row[dim] for dim in _identity_dims)) not in _member_keys for row in _peer_rows)):
                        raise _CalculationContextRefused(f'{_peer_label} values do not match the complete member domain.')
                    _coordinate_dims = _unchanged + _identity_dims
                    _values = {tuple((row.get(dim) for dim in _coordinate_dims)): row for row in _peer_rows}
                    _complete_peers = []
                    for partition in _partitions.values():
                        for member in _member_rows:
                            coordinate = {**partition, **{dim: member[dim] for dim in _identity_dims}}
                            empty_cell = {name: None for name in calculation_operand_dependencies(_peer_calc.base_measure, frame.members)[0]}
                            _complete_peers.append(
                                _values.get(tuple((coordinate[dim] for dim in _coordinate_dims)), {**coordinate, **empty_cell}),
                            )
                    _peer_rows = _complete_peers
                _peer_rows = await _complete_operand(
                    _peer_calc.base_measure, _peer_rows,
                    [dim for dim in dict.fromkeys([*frame.dim_cols, *_peer_dims]) if any(dim in row for row in _peer_rows)],
                    _peer_result, frame.coordinates,
                )
                level_peer_contexts[_peer_calc.name] = (_peer_dims, _peer_rows)
            if relative_context_sql is not None:
                context_result = result if relative_context_sql == result.get("calculation_sql") else await _execute_query(
                    model_id=model_id,
                    sql=relative_context_sql,
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    protocol=protocol,
                    include_hidden=is_technical_view,
                    persona_id=persona_id,
                    caption_dimensions=_caption_dims or None,
                )
                required = {column for column in columns if column in dim_names}
                for calc in frame.members:
                    if calc.ref_offset_dim:
                        required.update(calculation_operand_dependencies(calc.base_measure, frame.members)[0])
                relative_peer_rows = _calculation_context_rows(context_result, required, 'Relative member peer values')
                for relative_calc in frame.members:
                    if relative_calc.ref_offset_dim and relative_calc.name not in level_peer_contexts:
                        completed = await _complete_operand(relative_calc.base_measure, relative_peer_rows,
                            list(required & set(dim_names)), context_result, frame.coordinates)
                        level_peer_contexts[relative_calc.name] = (list(required & set(dim_names)), completed)
            from src.dax.mdx_calc_members import RUNNING_TOTAL_SEQUENCE_PREFIX, _extract_running_total_dim, resolve_hierarchy_result_dim
            _sequence_level_dims = calculation_level_dims
            _sequence_dim_cols = [column for column in columns if column in dim_names]
            for calc in frame.members or []:
                reference = str(getattr(calc, 'ref_offset_dim', '') or '')
                is_relative = bool(reference and getattr(calc, 'ref_offset', 0))
                is_running_total = getattr(calc, 'calc_type', None) == 'running_total'
                if is_running_total and calc.name in level_peer_contexts:
                    continue
                if not is_relative and (not is_running_total):
                    continue
                if is_relative:
                    if reference in relative_member_sequences:
                        continue
                    if result.get('truncated'):
                        raise _CalculationContextRefused('Relative member navigation requires an uncapped cell result.')
                    dimension = resolve_hierarchy_result_dim([reference], _sequence_dim_cols, _sequence_level_dims)
                    if dimension is None:
                        foreign = foreign_level_dims.get(reference.casefold(), ())
                        declared = _resolve_hierarchy_dimension_name(
                            dim_name=reference,
                            hierarchy_name=reference,
                            level_name=None,
                            dim_names=dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        )
                        dimension = declared if declared in columns and declared not in foreign else None
                    if dimension is None:
                        all_coordinate = any(
                            (ref.node.kind == 'ref' and len(ref.node.segments) >= 3 and (ref.node.segments[1].text.casefold() == reference.casefold()) and (parse_member_uname(ref.node.text)[2] == 'all') for ref in expression_references(
                                _mdx_axis_expr(frame.statement, 0) + ' ' + _mdx_axis_expr(frame.statement, 1)
                                + ' ' + _mdx_axis_expr(frame.axis_layout_statement or frame.statement, 0)
                                + ' ' + _mdx_axis_expr(frame.axis_layout_statement or frame.statement, 1))),
                        )
                        if all_coordinate and declared in dim_names:
                            # All stands on no column; another field may show this one.
                            relative_member_sequences[reference] = (reference if declared in foreign else declared, [None])
                            continue
                        raise _CalculationContextRefused(
                            f"The relative calculation refers to a hierarchy that is not on the rows or columns of this pivot. Add a level of '{reference}' to the pivot.",
                        )
                    sequence_key = reference
                else:
                    dimension = _extract_running_total_dim(calc.expression, _sequence_dim_cols, _sequence_level_dims)
                    if dimension is None:
                        continue
                    sequence_key = RUNNING_TOTAL_SEQUENCE_PREFIX + calc.name
                discovered = await get_dimension_members(
                    model_id,
                    dimension,
                    tenant_slug,
                    jwt_token,
                    persona_id=persona_id,
                    execution_context=True,
                    session_vars=_param_session_vars or None,
                )
                version = result.get('executed_deployed_version_id')
                epoch = result.get('executed_deploy_epoch')
                if discovered.get('complete') is not True or version is None or epoch is None or (discovered.get('executed_deployed_version_id') != version) or (discovered.get('executed_deploy_epoch') != epoch):
                    raise _CalculationContextRefused(
                        ('Relative member navigation' if is_relative else 'A running total') + ' requires complete member context from the same executed model deployment.',
                    )
                sequence_values = []
                for member in discovered['members']:
                    ref = member.get('member_ref')
                    path = parse_member_uname(ref)[3] if isinstance(ref, str) else []
                    sequence_values.append(path[-1] if path else member['value'])
                relative_member_sequences[sequence_key] = (dimension, sequence_values)
            frame.relative_member_sequences = relative_member_sequences
            frame.relative_peer_rows = relative_peer_rows
            frame.level_peer_contexts = level_peer_contexts
        if prepare_requeries:
            requery_results: dict[tuple, Any] = {}
            denom_requery_results: dict[tuple, Any] = {}
            rq_results_list = []
            _denom_keys = set()
            mathematical_keys = set()
            _rq_planned = False
            try:
                if frame.members:
                    from src.dax.mdx_calc_members import plan_aggregate_requeried as _plan_rq, build_requery_sql as _build_rq_sql, plan_denominator_requeried as _plan_denom_rq, build_denominator_requery_sql as _build_denom_rq_sql
                    from src.dax.mdx_calc_members import build_grouped_requery_sql, grouped_requery_rows, requery_batches
                    from src.dax.mdx_execute import classify_result_columns
                    dim_names_set = {d.get('name') or '' for d in dimensions_meta or []}
                    mathematical_members = _routed_mathematical_members(frame.statement, frame.members)
                    _dim_cols, _ = classify_result_columns(
                        columns,
                        rows,
                        measures_meta,
                        dimensions_meta,
                        caption_columns,
                        axis_aliases=axis_aliases,
                        hierarchy_defs=hierarchy_defs,
                        calculated_measures=[calc.name for calc in mathematical_members],
                    )
                    _cms = frame.members
                    _calculation_statement = frame.population_statement
                    _rq_axis_text = _mdx_axis_expr(_calculation_statement, 0) + ' ' + _mdx_axis_expr(_calculation_statement, 1) + ' ' + _mdx_where_expr(_calculation_statement)
                    _rq_queried = set(
                        _sql_measure_set(
                            _calculation_statement,
                            _rq_axis_text,
                            constant_measure_names=kpi_support_names,
                        ),
                    )
                    _rq_queried_folded = {name.casefold() for name in _rq_queried}
                    mathematical_inputs = [measure['name'] for measure in measures_meta
                                           if (measure.get('name') or '').casefold() in _rq_queried_folded]
                    _rq_queried.update(member.name for member in mathematical_members)
                    for calc in _cms:
                        if not parent_hierarchy_is_at_all(
                            calc, _dim_cols, calculation_level_dims, axis_aliases,
                        ):
                            continue
                        own, _others, _unsplit = split_slicer_by_hierarchy(
                            _mdx_where_expr(_calculation_statement), [tuple(calc.ref_member_parts[:2])],
                        )
                        if _mdx_extract_where_filters(
                            own, dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        ):
                            raise _UnsupportedReference(
                                f"{calc.name} asks for the parent of the {calc.ref_member_parts[1]} member in the report "
                                f"filter. Put {calc.ref_member_parts[1]} on the rows or columns to compare it with its parent."
                            )
                    if any(
                        (c.calc_type in ('aggregate_set', 'pct_grand_total', 'pct_parent', 'pct_row_total', 'pct_col_total', 'pct_axis_total') for c in _cms),
                    ):
                        _rq_planned = True
                    _rq_row_axis_dims = _axis_dimensions(1, _dim_cols)
                    _rq_col_axis_dims = _axis_dimensions(0, _dim_cols)
                    specs = _plan_rq(
                        _cms,
                        measures_meta,
                        model_slug or '',
                        _dim_cols,
                        rows,
                        queried_measures=_rq_queried or None,
                        axis_aliases=axis_aliases,
                        hierarchy_level_dims=calculation_level_dims,
                        mathematical_members=mathematical_members,
                        mathematical_inputs=mathematical_inputs,
                        rollups=frame.rollups,
                        subtotal_rows=select_non_detail_rows(rows),
                    )
                    _reference_filters = {}
                    for calc in _cms:
                        if calc.calc_type not in ('difference', 'pct_difference') or calc.ref_offset_dim:
                            continue
                        references = [reference.node for reference in expression_references(calc.expression) if reference.node.kind == 'ref' and len(reference.node.segments) >= 3 and (reference.node.segments[0].text.casefold() != 'measures') and all((segment.kind in ('name', 'key') for segment in reference.node.segments))]
                        _rq_planned = True
                        pins = {}
                        resolved = False
                        for node in references:
                            filters = _mdx_extract_where_filters(
                                node.text,
                                dim_names,
                                hierarchy_level_dim_map=hierarchy_level_dim_map,
                                hierarchy_default_dim_map=hierarchy_default_dim_map,
                            )
                            resolved = resolved or bool(filters)
                            if parse_member_uname(node.text)[2] == 'all':
                                resolved = resolved or _resolve_hierarchy_dimension_name(
                                    dim_name=node.segments[0].text,
                                    hierarchy_name=node.segments[1].text,
                                    level_name=None,
                                    dim_names=dim_names,
                                    hierarchy_level_dim_map=hierarchy_level_dim_map,
                                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                                ) in dim_names
                            _merge_mdx_member_filter_scope(pins, filters, context='calculated member reference')
                        if not resolved:
                            raise ValueError(f'The reference member of {calc.name} could not be resolved.')
                        hierarchy = calc.ref_member_parts[1] if len(calc.ref_member_parts) > 1 else ""
                        shown = _member_filter_dimensions(pins) & foreign_level_dims.get(hierarchy.casefold(), set())
                        if shown:
                            raise _UnsupportedReference(
                                f"{calc.name} refers to a member of {hierarchy} that also selects {', '.join(sorted(shown))}, "
                                "and the report shows that field separately. Remove the field from the report, or refer "
                                "to a member above that level."
                            )
                        _reference_filters[calc.name] = pins
                    denom_specs = _plan_denom_rq(
                        _cms,
                        measures_meta,
                        model_slug or '',
                        _dim_cols,
                        rows,
                        row_axis_dims=_rq_row_axis_dims,
                        col_axis_dims=_rq_col_axis_dims,
                        hierarchy_level_dims=calculation_level_dims,
                        axis_aliases=axis_aliases,
                        force_reaggregation=frame.force_reaggregation,
                        rollups=frame.rollups,
                        subtotal_rows=select_non_detail_rows(rows),
                        reference_filters=_reference_filters,
                    )
                    operand_identities = {}
                    operand_grains = {}
                    for spec in [*specs, *denom_specs]:
                        identity = {axis_aliases.get(dim, dim): list(values) for dim, values in frame.coordinates.items()}
                        for dim in getattr(spec, "reference_dims", ()):
                            identity.pop(axis_aliases.get(dim, dim), None)
                        for index, (dim, value) in enumerate(zip(spec.partition_dims, spec.partition_values)):
                            raw = spec.partition_raw_values[index] if index < len(spec.partition_raw_values) else value
                            identity[axis_aliases.get(dim, dim)] = [raw]
                        identity.update(
                            {axis_aliases.get(dim, dim): list(values) for dim, values in spec.partition_member_sets.items()},
                        )
                        # A total has only its retained coordinates, not the displayed leaf.
                        if not getattr(spec, "reference_dims", None):
                            retained = {axis_aliases.get(dim, dim) for dim in spec.partition_dims}
                            identity = {dim: values for dim, values in identity.items()
                                        if dim not in {axis_aliases.get(d, d) for d in frame.dim_cols} or dim in retained}
                        operand_identities[id(spec)] = identity
                        grain = {axis_aliases.get(dim, dim) for dim in frame.dim_cols}
                        consuming = next((calc for calc in frame.members
                                          if calc.calc_type in ("difference", "pct_difference")
                                          and calc.name == spec.calc_name), None)
                        reference_hierarchy = consuming.ref_member_parts[1].casefold() if consuming and len(consuming.ref_member_parts) > 1 else ""
                        if reference_hierarchy and any(
                            len(ref.node.segments) >= 2 and ref.node.segments[1].text.casefold() == reference_hierarchy
                            for ref in expression_references(_mdx_axis_expr(frame.statement, 0) + " " + _mdx_axis_expr(frame.statement, 1))
                        ):
                            grain.update(axis_aliases.get(dim, dim) for dim in spec.partition_member_sets)
                        operand_grains[id(spec)] = grain
                    _translate_requery_partition_identifiers(
                        agg_specs=specs,
                        denom_specs=denom_specs,
                        axis_aliases=axis_aliases,
                    )
                    if specs or denom_specs:
                        _rq_planned = True
                        _rq_where_expr = _mdx_where_expr(_calculation_statement)
                        _rq_where_filters = _mdx_extract_where_filters(
                            _rq_where_expr,
                            dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        ) if _rq_where_expr else {}
                        _rq_slicer_filters = _replace_member_filter_coordinates(_rq_where_filters, set(frame.coordinates))
                        _rq_sub_filters = _mdx_extract_subselect_filters(
                            _calculation_statement,
                            dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        )
                        _merge_mdx_member_filter_scope(
                            _rq_where_filters,
                            _rq_sub_filters,
                            context='subselect/requery filters',
                        )
                        _rq_axis_member_filters = _mdx_extract_axis_member_filters(
                            _mdx_axis_expr(_calculation_statement, 0) + ' ' + _mdx_axis_expr(_calculation_statement, 1),
                            dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                            calc_members=_cms,
                        )
                        _merge_mdx_member_filter_scope(
                            _rq_where_filters,
                            _rq_axis_member_filters,
                            context='axis/requery filters',
                        )
                        # The coordinates of a cell: those of its frame and of the axes.
                        _rq_cell_filters = {dim: list(values) for dim, values in frame.coordinates.items()}
                        _merge_mdx_member_filter_scope(
                            _rq_cell_filters,
                            _rq_axis_member_filters,
                            context='reference report coordinates',
                        )

                        def _reference_slicer(sp):
                            """The slicer that stays when the calculation names a member.

                            All keeps the whole slicer. A parent or a named member
                            replaces what the slicer selects through its own hierarchy.
                            """
                            calc = next(calc for calc in _cms if calc.name == sp.calc_name)
                            if sp.all_member or len(calc.ref_member_parts) < 2:
                                return _rq_slicer_filters
                            return _slicer_beside_hierarchies(
                                _rq_where_expr, [tuple(calc.ref_member_parts[:2])], sp.reference_dims, sp.calc_name,
                                lambda text: _replace_member_filter_coordinates(_mdx_extract_where_filters(
                                    text, dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                                ), set(frame.coordinates)),
                            )

                        _rq_where_sql = _build_where_sql_clauses(
                            _rq_where_filters,
                            lambda n: _qi('postgresql', n),
                            dim_type_map=_dim_type_map_from_meta(dimensions_meta),
                        ) if _rq_where_filters else []
                        _rq_label_filters = _translate_label_filter_calls(
                            _mdx_axis_expr(_calculation_statement, 0) + ' ' + _mdx_axis_expr(_calculation_statement, 1),
                            dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                            quote_fn=lambda n: _qi('postgresql', n),
                        )
                        for _lf in _rq_label_filters:
                            _rq_where_sql.append(_lf.sql_clause)
                        _rq_survivor_axis_text = _mdx_axis_expr(_calculation_statement, 0) + ' ' + _mdx_axis_expr(_calculation_statement, 1)
                        _rq_topn_spec = _extract_topn_spec(_rq_survivor_axis_text)
                        _rq_val_filter = _extract_filter_spec(
                            _rq_survivor_axis_text,
                            {m.get('name', '') for m in measures_meta if m.get('name')},
                        )
                        # Only a custom group and a row or column total cover the members
                        # that a ranking or value filter keeps; a parent or All does not.
                        if (_rq_topn_spec is not None or _rq_val_filter is not None) and rows and (
                            specs or any(not sp.reference_dims for sp in denom_specs)
                        ):
                            _rq_topn_pred, _rq_topn_grain_cols = _topn_requery_survivor_predicate(
                                rows=rows,
                                columns=columns,
                                dim_names_set=dim_names_set,
                                axis_aliases=axis_aliases,
                                dimensions_meta=dimensions_meta,
                            )
                            if _rq_topn_pred is not None:
                                _rq_where_sql.append(_rq_topn_pred)
                            elif _rq_topn_grain_cols:
                                logger.warning(
                                    '[XMLA-TOPN] could not resolve Top-N member set for calc-member re-query denominator (grain cols=%s, rows=%d); denominator would be unconstrained',
                                    _rq_topn_grain_cols,
                                    len(rows),
                                )
                                raise ValueError(
                                    'Top-N or value-filtered pivot calculated-member denominator could not be constrained to the surviving member set.',
                                )
                        _rq_dim_types = _dim_type_map_from_meta(dimensions_meta)
                        for sp in specs:
                            sp.extra_where = _rq_where_sql
                            sp.dim_types = _rq_dim_types
                        for sp in denom_specs:
                            sp.extra_where = list(_rq_where_sql)
                            if frame.coordinates and not sp.reference_dims:
                                retained = {dimension: values for dimension, values in frame.coordinates.items()
                                            if dimension not in frame.dim_cols or dimension in sp.partition_dims}
                                scoped = _replace_member_filter_coordinates(_rq_where_filters, set(retained))
                                _merge_mdx_member_filter_scope(scoped, retained, context="operand denominator coordinates")
                                _merge_mdx_member_filter_scope(scoped, _rq_sub_filters, context="operand denominator subcube")
                                sp.extra_where = _build_where_sql_clauses(scoped, lambda n: _qi("postgresql", n), dim_type_map=_rq_dim_types)
                                sp.extra_where += [lf.sql_clause for lf in _rq_label_filters]
                            if sp.reference_dims:
                                # The reference lifts what the axes list or keep, not a slicer
                                # that filters the same column through another field.
                                reference_context = _replace_member_filter_coordinates(_rq_cell_filters, sp.reference_dims)
                                _merge_mdx_member_filter_scope(reference_context, _reference_slicer(sp), context='reference slicer')
                                _merge_mdx_member_filter_scope(reference_context, _rq_sub_filters, context='reference subcube')
                                sp.extra_where = _build_where_sql_clauses(
                                    reference_context,
                                    lambda n: _qi('postgresql', n),
                                    dim_type_map=_rq_dim_types,
                                ) + [lf.sql_clause for lf in _rq_label_filters if lf.dim_ref not in sp.reference_dims]
                            sp.dim_types = _rq_dim_types
                        async def _exec_one(build_sql, sp, *, require_row=False, undefined_inputs=()):
                            calc_name, measure_name, part_key = sp.calc_name, sp.measure_name, sp.partition_key
                            try:
                                rq_sql = build_sql()
                                rq_result = await _execute_query(
                                    sql=rq_sql,
                                    model_id=model_id or '',
                                    tenant_slug=tenant_slug,
                                    jwt_token=jwt_token,
                                    protocol='jdbc',
                                    include_hidden=is_technical_view,
                                    persona_id=persona_id,
                                )
                                rq_result = {**rq_result, "calculation_sql": rq_sql}
                                rq_rows = rq_result.get('rows', [])
                                if rq_rows:
                                    if getattr(sp, 'mathematical_members', None):
                                        return ((calc_name, measure_name, part_key), {
                                            member.name: rq_rows[0][member.name] for member in sp.mathematical_members
                                        })
                                    identity = operand_identities[id(sp)]
                                    pins = {dim: values[0] for dim, values in identity.items() if len(values) == 1}
                                    source_grain = operand_grains[id(sp)]
                                    coordinate_dims = [dim for dim in pins if dim in source_grain]
                                    rq_rows = [dict(row, **pins) for row in rq_rows]
                                    rq_rows = await _complete_operand(measure_name, rq_rows, coordinate_dims, rq_result, identity)
                                    return ((calc_name, measure_name, part_key), rq_rows[0].get(measure_name))
                                if require_row:
                                    raise _CalculationContextRefused('The model owner returned no row for a required custom-group aggregate.')
                                return ((calc_name, measure_name, part_key), None)
                            except QueryRouterError as exc:
                                input_names = {name.casefold() for name in (measure_name, *undefined_inputs)}
                                if any(name.casefold() in input_names for name in exc.undefined_grain_measures):
                                    return ((calc_name, measure_name, part_key), None)
                                return ((calc_name, measure_name, part_key), exc)
                            except Exception as exc:
                                # Finish the bounded reads before faulting the whole request.
                                return ((calc_name, measure_name, part_key), exc)

                        async def _exec_requery(sp):
                            return await _exec_one(lambda: _build_rq_sql(sp), sp, require_row=True)

                        async def _exec_requery_batch(batch):
                            """One grouped statement for a batch; a member it does not name is asked for alone."""
                            found = [None] * len(batch)
                            if len(batch) > 1:
                                measure = batch[0].measure_name
                                try:
                                    rq_sql, fields = build_grouped_requery_sql(batch[0])
                                    rq_result = await _execute_query(
                                        sql=rq_sql, model_id=model_id or '', tenant_slug=tenant_slug,
                                        jwt_token=jwt_token, protocol='jdbc', include_hidden=is_technical_view,
                                        persona_id=persona_id,
                                    )
                                    found = grouped_requery_rows(batch, fields, _calculation_context_rows(
                                        rq_result, {measure, *fields}, f'{measure} calculation inputs',
                                    ))
                                except Exception as exc:
                                    undefined = isinstance(exc, QueryRouterError) and measure.casefold() in {
                                        name.casefold() for name in exc.undefined_grain_measures}
                                    return [((sp.calc_name, sp.measure_name, sp.partition_key),
                                             None if undefined else exc) for sp in batch]
                            return [
                                ((sp.calc_name, sp.measure_name, sp.partition_key), row[sp.measure_name])
                                if row is not None else await _exec_requery(sp)
                                for sp, row in zip(batch, found)
                            ]

                        async def _exec_denom_requery(sp):
                            from dataclasses import replace
                            from src.dax.mdx_mathematical_sql import append_mathematical_projections

                            inputs, dependencies = calculation_operand_dependencies(sp.measure_name, frame.members)
                            dependency_names = {calc.name.casefold() for calc in dependencies}
                            operand_math = [calc for calc in mathematical_members
                                            if calc.name.casefold() in dependency_names]
                            return await _exec_one(
                                lambda: append_mathematical_projections(_build_denom_rq_sql(
                                    replace(sp, owner_aggregate=True) if dependencies else sp,
                                    measure_names=inputs if dependencies else None,
                                ), operand_math),
                                sp,
                                undefined_inputs=inputs if dependencies and sp.calc_name not in _reference_filters else (),
                            )
                        rq_batches = requery_batches(specs)
                        rq_answers = await _gather_bounded(
                            [lambda batch=batch: _exec_requery_batch(batch) for batch in rq_batches]
                            + [lambda sp=sp: _exec_denom_requery(sp) for sp in denom_specs],
                            _subtotal_grain_concurrency(),
                        )
                        rq_results_list = [answer for answers in rq_answers[:len(rq_batches)] for answer in answers]
                        rq_results_list += rq_answers[len(rq_batches):]
                        _denom_keys = {(sp.calc_name, sp.measure_name, sp.partition_key) for sp in denom_specs}
                        mathematical_keys = {(sp.calc_name, sp.measure_name, sp.partition_key)
                                             for sp in specs if sp.mathematical_members}
            except _CalculationContextRefused:
                raise
            except ValueError as exc:
                if _rq_planned:
                    raise _CalculationContextRefused("Calculated-member re-query planning failed.") from exc
                raise

            # Preserve governed refusals if another input in the same batch also failed.
            for _, value in rq_results_list:
                if isinstance(value, QueryRouterError):
                    raise value
            for key, value in rq_results_list:
                if isinstance(value, _IncompleteExecuteResult):
                    raise _CalculationContextRefused("The calculation requires a complete result from its deployment.") from value
                if isinstance(value, (QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded)):
                    raise _CalculationContextRefused("A calculated-member re-query exceeded a resource limit.") from value
                if isinstance(value, Exception):
                    raise value
                if key in mathematical_keys and value is not None:
                    for name, measure_value in value.items():
                        requery_results[key[0], name, key[2]] = measure_value
                elif key in _denom_keys:
                    denom_requery_results[key[0], key[2]] = value
                elif value is not None:
                    requery_results[key] = value
            frame.requery_results = requery_results
            frame.denom_requery_results = denom_requery_results

        return frame

    try:
        sql, protocol = _translate_detail()
    except ValueError as exc:
        # Log the STATEMENT, not only the message. A translation refusal is
        # almost always a client sending a shape the translator does not handle,
        # and without the statement the report is undiagnosable: the message
        # names a dimension but not the expression it appeared in. Bug-9779 was
        # invisible for exactly this reason -- the refusal was in the log, the
        # query that caused it was not, and it could not be reproduced by
        # guessing the shape.
        logger.warning(
            "Execute translation failed: %s | stmt=%r", exc, dax_statement[:2000],
        )
        return _soap_fault(str(exc), "Client")
    if member_bounds is not None:
        # Bug-10941: this gateway's own request for the first and last member
        # of a field. The member request just translated is asked for those
        # two values only; binding, security and routing are unchanged.
        try:
            if protocol != "jdbc" or not sql:
                raise ValueError(
                    "The first and last member can be read for one field of the model only."
                )
            _bounds_field = member_request_field(sql)
            sql = member_bounds_sql(sql)
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
    logger.info("[XMLA-EXEC] stmt=%r -> SQL=%r protocol=%s", dax_statement[:2000], sql[:600], protocol)

    # Bug-8285: ask the router to project friendly member captions for any axis
    # dimension it captions (Bug-10627: hierarchy-level display attributes), so the Execute axis can
    # render display names instead of raw keys (the consumer,
    # _normalize_member_captions, reads the returned <dim>__caption column).
    _caption_dims = (
        [] if member_bounds is not None
        else _caption_dimension_names(dimensions_meta, hierarchy_defs)
    )
    # Bug-10945: a measure the router reports as having no value at this
    # statement's grain (a prior-period figure with no period on the report,
    # which is its grand total) is an empty cell, as in Analysis Services, not
    # a failed query. The statement is asked again without it. Only the
    # router's typed outcome does this -- it is raised after binding and every
    # security check -- so any refusal, of the first query or of the one asked
    # again, is still the answer to the whole Execute.
    _undefined_measures: list[str] = []
    # Bug-10966: at the statement's own grain the user is told why, with the
    # router's reason. A measure the user placed on the report fails the whole
    # statement with it. A calculated member that reads such a measure reports
    # it as a cell error and the statement succeeds, so a client can create
    # the member before a date is on the report. A grand total above a period
    # stays an empty cell (subtotal grains, below).
    _undefined_reasons: dict[str, str] = {}
    # A time comparison on a report that holds a period, shown above the level
    # the comparison is made by (prior month on a report of years), or on a
    # hierarchy with no such level: its cells are empty and the report is
    # shown. Told from the case above by the router's typed cause only.
    _empty_cell_measures: set[str] = set()
    _known_measures = {str(m.get("name") or "").lower() for m in measures_meta}
    _measure_captions = {
        str(m.get("name") or "").lower(): str(m.get("display_name") or m.get("name") or "")
        for m in measures_meta
    }

    # Bug-9766/9768: query generation/merging is the one place hierarchy
    # rollups and attribute_rollups are deliberately combined -- both produce
    # the same SubtotalHierarchy shape and share this tested grain machinery.
    # Multi-rollup LNE has already been admitted only for the supported
    # time-hierarchy/non-time-peer shape; flat-attribute LNE remains excluded
    # from that multi-rollup path.
    # Bug-10973: in the order the statement writes them on each axis.
    all_rollups = _rollups_in_written_order(
        subtotal_hierarchies + attribute_rollups, col_expr, row_expr,
    )

    def _subtotal_scope():
        mdx_dims = _mdx_extract_dimensions(
            col_expr + " " + row_expr,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        all_text = col_expr + " " + row_expr + " " + _mdx_where_expr(dax_statement)
        # Same shared derivation as the detail SQL (Bug-8751 review finding 1):
        # the GRAIN queries must project the same measure columns the detail
        # query does, or the merged result carries a measure at detail grain that
        # the subtotal rows are missing.
        mdx_measures = _sql_measure_set(
            dax_statement, all_text,
            constant_measure_names=kpi_support_names,
        )
        scope = report_filters if report_filters is not None else _mdx_report_filter_scope(
            dax_statement, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        where_filters = {name: list(values) for name, values in scope[0].items()}
        # Bug-5548: an enumerated member set on the axis must restrict the
        # subtotal/grand-total GRAIN queries too, otherwise filtered detail rows
        # would sit beneath an unfiltered subtotal (the Bug-1050 class of fault).
        # Mirrors the detail-SQL merge in _mdx_to_sql; a bare .Members expansion
        # adds nothing.
        _grain_axis_filters = _mdx_extract_axis_member_filters(
            col_expr + " " + row_expr, dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
            calc_members=axis_calc_members,
        )
        _merge_mdx_member_filter_scope(
            where_filters, _grain_axis_filters, context="axis/grain filters",
        )
        measure_canonical: dict[str, str] = {}
        for m in measures_meta:
            mname = m.get("name", "")
            if mname:
                measure_canonical[mname.lower()] = mname

        _subtotal_dim_types = _dim_type_map_from_meta(dimensions_meta)
        where_sql = _build_where_sql_clauses(
            where_filters, lambda n: _qi("postgresql", n),
            dim_type_map=_subtotal_dim_types,
        )
        # F-002-02: the subtotal / grand-total GRAIN queries must honour the
        # same label filters (Begins/Ends-With, Contains) the detail SQL path
        # applies — otherwise an expanded pivot with a label filter shows
        # filtered detail rows beneath an unfiltered subtotal/grand total.
        # Subselect slicers are already merged above (Bug-1050); label filters
        # live in the axis expressions, not the WHERE clause, so extract them
        # from col_expr + row_expr here.
        # Bug-8925/Bug-8926: the SAME translator as the detail-SQL path, so a
        # label-filter shape supported by one path can never be silently ignored
        # by another. The rendered clause is reused verbatim.
        _subtotal_label_filters = _translate_label_filter_calls(
            col_expr + " " + row_expr,
            dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
            quote_fn=lambda n: _qi("postgresql", n),
        )
        for _lf in _subtotal_label_filters:
            where_sql.append(_lf.sql_clause)

        return {
            "mdx_dims": mdx_dims,
            "mdx_measures": mdx_measures,
            "measure_canonical": measure_canonical,
            "where_sql_clauses": where_sql,
            "model_slug": model_slug,
            "measures_meta": measures_meta,
        }, _grain_axis_filters, _subtotal_label_filters

    def _plan_subtotals(grain_inputs, mathematical_members):
        budget = _subtotal_grain_budget()
        if len(all_rollups) == 1:
            queries = _build_subtotal_queries(
                **grain_inputs, hierarchy=all_rollups[0],
                mathematical_members=mathematical_members,
            )
            if len(queries) > budget:
                raise RollupGrainBudgetExceeded(len(queries), budget, 1)
            return queries
        return _build_multi_subtotal_queries(
            **grain_inputs, hierarchies=all_rollups,
            mathematical_members=mathematical_members, max_grain_queries=budget,
        )

    def _measureless_all_grain(query, measures):
        if not query.sql and not measures and not query.dim_cols:
            return _GrainResult(query=query, columns=[], rows=[{}])
        return None

    async def _run_lattice(queries, grain_inputs, *, include_detail=False):
        options = {key: value for key, value in grain_inputs.items() if key != "mdx_dims"}
        synthetic, planned = [], []
        for query in queries:
            structural_row = _measureless_all_grain(query, options["mdx_measures"])
            if structural_row is None:
                planned.append(query)
            else:
                synthetic.append(structural_row)
        if not planned or (not include_detail and len(planned) == 1):
            return None
        try:
            lattice = (
                _detail_lattice_query(sql, protocol, planned, **options)
                if include_detail else _build_lattice_query(planned, **options)
            )
            result = await _execute_query(
                model_id=model_id, sql=lattice.sql, tenant_slug=tenant_slug,
                jwt_token=jwt_token, protocol=lattice.protocol,
                include_hidden=is_technical_view, persona_id=persona_id,
                force_route="source", grouping_sets=lattice.grouping_sets,
                caption_dimensions=_caption_dims or None,
            )
            if result.get("truncated"):
                raise LatticeUnavailable("the combined result exceeds the row limit")
            parts = _split_lattice_results(
                lattice, result.get("columns", []), result.get("rows", []),
                caption_columns=result.get("caption_columns") or {},
            )
        except GatewayQueryRateLimitExceeded:
            raise
        except (LatticeUnavailable, QueryRouterError, QueryByteCeilingExceeded, _IncompleteExecuteResult) as exc:
            logger.info("[XMLA-SUBTOTAL-LATTICE] separate reads required: %s", exc)
            return None
        logger.info("[XMLA-SUBTOTAL-LATTICE] grains=%d served by one query", len(parts))
        return result, parts + synthetic

    grain_scope = None
    combined_subtotals = None

    async def _detail_query() -> dict[str, Any]:
        nonlocal sql, protocol, grain_scope, combined_subtotals
        if (
            sql and all_rollups and not axis_calc_members
            and not kpi_support_names and not session_cube_query and not nested
            and member_bounds is None and rank_candidates is None
            and not _member_drills and not drilldown_plans
        ):
            grain_scope = _subtotal_scope()
            grain_inputs = grain_scope[0]
            planned = _plan_subtotals(grain_inputs, None)
            folded = await _run_lattice(planned, grain_inputs, include_detail=True)
            if folded is not None:
                combined, (detail, *combined_subtotals) = folded
                return {
                    **combined, "columns": detail.columns, "rows": detail.rows,
                    "caption_columns": detail.caption_columns,
                }
        while True:
            if not sql:
                # Nothing to ask the model for: the statement names no measure
                # and groups by nothing (Bug-10965), or every measure it asks
                # for is undefined here. One row of empty cells.
                return {"columns": [], "rows": [{}]}
            try:
                return await _execute_query(
                    model_id=model_id,
                    sql=sql,
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    protocol=protocol,
                    include_hidden=is_technical_view,
                    persona_id=persona_id,
                    caption_dimensions=_caption_dims or None,
                )
            except QueryRouterError as exc:
                newly = [
                    name for name in exc.undefined_grain_measures
                    if name.lower() in _known_measures
                    and name.lower() not in {u.lower() for u in _undefined_measures}
                ]
                if not newly or protocol != "jdbc":
                    raise
                _undefined_measures.extend(newly)
                if exc.undefined_above_comparison_level:
                    _empty_cell_measures.update(name.lower() for name in newly)
                else:
                    # The router's reason, with the measure it is about named
                    # as the field list shows it.
                    _undefined_reasons.update({
                        name: _reason_with_caption(
                            exc.detail, [name], _measure_captions,
                        )
                        for name in newly
                    })
                try:
                    sql, protocol = _translate_detail(
                        frozenset(name.lower() for name in _undefined_measures),
                        frozenset(_empty_cell_measures),
                    )
                except DisplayedMeasureUndefined as displayed:
                    # Bug-10966: the user placed this measure on the report
                    # and the router says it has no value at the report's own
                    # grain. The whole statement fails with the router's
                    # reason. (A calculated member that only reads such a
                    # measure keeps the cell error, below.)
                    raise _StatementUnanswerable(_reason_with_caption(
                        exc.detail, list(displayed.measures), _measure_captions,
                    )) from exc
                logger.info(
                    "[XMLA-EXEC] no value for %s at this grain; the cells "
                    "report why -> SQL=%r", _undefined_measures, sql[:600],
                )

    inflight = asyncio.ensure_future(_detail_query())
    try:
        result = await inflight
    except asyncio.CancelledError:
        if not (cancel_key and _consume_client_cancel()):
            raise
        logger.info(
            "XMLA Execute cancelled by client Cancel request (session=%r)",
            session_id,
        )
        return _soap_fault("Query cancelled by client request.", "Client")
    except (QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
        logger.warning("Bug-7745: gateway resource limit: %s", exc)
        return _soap_fault(str(exc), "Client")
    except RollupGrainBudgetExceeded as exc:
        return _subtotal_budget_fault(exc)
    except _StatementUnanswerable as exc:
        logger.info(
            "[XMLA-EXEC] a displayed measure has no value at the statement's "
            "grain; the statement fails: %s", exc,
        )
        return _soap_fault(str(exc), "Client")
    except QueryRouterError as exc:
        return _router_error_fault(exc)
    except ValueError as exc:
        return _soap_fault(scrub_url_from_text(str(exc)), "Client")
    except Exception as exc:
        return _xmla_request_error(exc)

    if member_bounds is not None:
        # The two values are the field's member keys: read by its declared
        # type, as every member list is, so a date key stays a date.
        _bounds_row = normalize_declared_member_rows(
            [FIRST_MEMBER_COLUMN, LAST_MEMBER_COLUMN],
            (result.get("rows") or [{}])[:1],
            dimensions_meta,
            {FIRST_MEMBER_COLUMN: _bounds_field, LAST_MEMBER_COLUMN: _bounds_field},
        )[0]
        member_bounds.first = _bounds_row.get(FIRST_MEMBER_COLUMN)
        member_bounds.last = _bounds_row.get(LAST_MEMBER_COLUMN)
        member_bounds.answered = True
        return _soap_response(
            '<tns:ExecuteResponse/>', session_id=session_id,
        )
    result = _with_empty_measures(result, _undefined_measures)
    if rank_candidates is not None:
        try:
            result = await _complete_rank_candidate_rows(
                dax_statement, rank_candidates.axis, result, dimensions_meta, hierarchy_defs,
                subtotal_hierarchies + attribute_rollups, axis_calc_members, measures_meta, _read_member_domain,
            )
            rank_candidates.count = len(result["rows"])
        except QueryRouterError as exc:
            return _router_error_fault(exc)
        except (ValueError, QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
            return _soap_fault(str(exc), "Client")
    columns = result.get("columns", [])
    rows = result.get("rows", [])
    from src.dax.mdx_calc_members import CalculationContext
    from src.dax.mdx_execute import classify_result_columns
    calculation_dims = []
    if axis_calc_members:
        calculation_dims, _ = classify_result_columns(
            columns, rows, measures_meta, dimensions_meta, caption_columns=result.get("caption_columns"),
            hierarchy_defs=hierarchy_defs,
            calculated_measures=[calc.name for calc in _routed_mathematical_members(dax_statement, axis_calc_members)],
        )
    calculation_frame = CalculationContext(
        "", axis_calc_members, dax_statement,
        all_member_population_statement(calculation_context) if calculation_context is not None else dax_statement,
        {**result, "calculation_sql": sql}, calculation_dims,
        axis_layout_statement=calculation_context or dax_statement,
        # After an expand the shown rows are not the whole population, so a
        # total is asked for instead of added up from them (Bug-19607).
        force_reaggregation=(
            calculation_context is not None or bool(_member_drills) or bool(drilldown_plans)
        ),
        rollups=all_rollups,
        result_dimensions_meta=dimensions_meta, axis_aliases=_calculation_axis_aliases,
    )
    try:
        await _prepare_calculation_context(calculation_frame, prepare_requeries=False)
    except QueryRouterError as exc:
        return _router_error_fault(exc)
    except (ValueError, QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
        return _soap_fault(str(exc), "Client")
    except _discovery_httpx().HTTPError as exc:
        if isinstance(exc, _discovery_httpx().HTTPStatusError):
            if exc.response.status_code == 401:
                raise
            if exc.response.status_code == 403:
                return _soap_fault("The requested member context is not available to this user.", "Client", status_code=403)
            if 400 <= exc.response.status_code < 500:
                return _soap_fault("Relative member navigation requires complete member context from the same executed model deployment.", "Client")
        logger.warning("Required member context could not be read: %s", exc)
        return _metadata_unavailable_fault()
    except Exception as exc:
        logger.warning("Required calculation peer context failed: %s", exc)
        return _metadata_unavailable_fault()
    relative_member_sequences = calculation_frame.relative_member_sequences
    relative_peer_rows = calculation_frame.relative_peer_rows
    level_peer_contexts = calculation_frame.level_peer_contexts
    response_statement = dax_statement

    # Bug-10652: which result columns are member captions is declared by the
    # router, never inferred from a column-name suffix.
    caption_columns: dict[str, str] = dict(result.get("caption_columns") or {})

    if result.get("truncated"):
        if drilldown_plans:
            return _soap_fault("Drilldown requires complete member results.", "Client")
        if all_rollups or (evaluated_members and kpi_axis_dimensions):
            return _soap_fault("The query needs complete member results. Narrow the selection and retry.", "Client")

    # Bug-6658 (F-002-04): "Show items with no data". SSAS renders every member
    # of an axis level — including members with zero facts — when NON EMPTY is
    # ABSENT. The fact-driven GROUP BY only returns members present in facts, so
    # without this the pivot silently drops zero-activity members (a planner
    # cannot see a product/period/entity with no activity). When an axis omits
    # NON EMPTY, fetch the member domain and union the absent members in with
    # empty (NULL) cells, making NON EMPTY an explicit PRUNING operation rather
    # than the only behaviour. The totals of the added members follow below.
    subselect_member_filters = None
    _returned_rows = rows
    _empty_cells: dict[str, Any] | None = None
    # A private grouping's levels are not columns of the model.
    if (not subtotal_hierarchies or session_cube_query is None) and rank_candidates is None and not member_domain_probe:
        _grouped_level_cols = (
            {col for g in session_cube_query.groupings.values() for col in g["level_columns"]}
            if session_cube_query is not None else set()
        )
        # Parse on the full protocol surface, before grouped levels are
        # excluded from ordinary empty-member restoration below.
        subselect_member_filters = _mdx_extract_subselect_filters(
            dax_statement, dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        async def read_restored_members(dimension, key_dims, filters):
            if result.get("truncated"):
                raise ValueError("Showing all members requires complete cell rows.")
            return await _read_member_domain(
                key_dims, filters, result, caption_dimension=dimension,
            )

        try:
            rows = await _restore_empty_axis_members(
                dax_statement=dax_statement,
                columns=columns,
                rows=rows,
                dimensions_meta=dimensions_meta,
                measures_meta=measures_meta,
                dim_names=dim_names - _grouped_level_cols,
                hierarchy_level_dim_map={
                    k: v for k, v in hierarchy_level_dim_map.items()
                    if not (set(v.values()) & _grouped_level_cols)
                },
                hierarchy_default_dim_map={
                    k: v for k, v in hierarchy_default_dim_map.items()
                    if v not in _grouped_level_cols
                },
                model_id=model_id,
                tenant_slug=tenant_slug,
                jwt_token=jwt_token,
                persona_id=persona_id,
                caption_columns=caption_columns,
                calc_members=axis_calc_members,
                model_slug=model_slug,
                execute=_execute_query,
                read_member_domain=read_restored_members,
                # Read on the full protocol surface: a grouped level may stand in a filter.
                report_filters=(report_filters or _mdx_report_filter_scope(
                    dax_statement, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
                ))[0],
                complete=result.get("truncated") is False,
                rollups=all_rollups,
            )
            _known = {id(row) for row in _returned_rows}
            _empty_cells = next((row for row in rows if id(row) not in _known), None)
        except QueryRouterError as exc:
            return _router_error_fault(exc)
        except (ValueError, QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
            return _soap_fault(str(exc), "Client")

    if _children_parent_order:
        try:
            rows = order_children_by_parent(
                rows, _children_parent_order, _dim_type_map_from_meta(dimensions_meta),
            )
        except (KeyError, ValueError) as exc:
            logger.warning("Hierarchy children could not be ordered: %s", exc)
            return _soap_fault("The requested hierarchy children are unavailable.", "Client")

    subtotal_info = None
    # Bug-9837: every requested subtotal grain is required.  A failed grain
    # faults the whole Execute instead of returning a plausible partial cube.
    _failed_grain_labels: list[str] = []
    if all_rollups and rows:
        subtotal_info = all_rollups[0] if len(all_rollups) == 1 else None

        grain_inputs, _grain_axis_filters, _subtotal_label_filters = (
            grain_scope if grain_scope is not None else _subtotal_scope()
        )
        mdx_measures = grain_inputs["mdx_measures"]
        measure_canonical = grain_inputs["measure_canonical"]
        where_sql = grain_inputs["where_sql_clauses"]
        _subtotal_dim_types = _dim_type_map_from_meta(dimensions_meta)
        # F-002-01: a Top-N (TopCount/BottomCount) pivot applies its ranking as an
        # ``ORDER BY <measure> ... LIMIT N`` on the DETAIL query only. The subtotal
        # / grand-total grain queries below are built from ``where_sql`` and would
        # otherwise aggregate every member, so a Top-5 pivot showing five rows can
        # print a grand total that includes the hidden sixth-and-later members — a
        # silently wrong board-pack number. Resolve the ranked member set ONCE from
        # the detail result (already limited to the survivors) and constrain every
        # grain query to exactly those surviving detail-grain member tuples, so the
        # visible members and every subtotal / grand total agree.
        _topn_axis_text = col_expr + " " + row_expr
        _subtotal_topn = _extract_topn_spec(_topn_axis_text)
        _subtotal_val_filter = _extract_filter_spec(
            _topn_axis_text,
            {m.get("name", "") for m in measures_meta if m.get("name")},
        )
        if _subtotal_topn is not None or _subtotal_val_filter is not None:
            # Constrain by the FULL detail grain: the detail query's LIMIT N was
            # applied to the hierarchy-EXPANDED grain (all levels), so the
            # surviving member set is the set of distinct dimension-column tuples
            # actually present in the detail result. Derive the grain columns from
            # the result columns (every dimension column the rows carry), not from
            # the un-expanded axis dims, so a Top-N over an expanded hierarchy is
            # constrained at the same grain the survivors were ranked at.
            _topn_grain_cols = [c for c in columns if c in dim_names]
            _topn_pred = _topn_member_predicate(
                detail_rows=_returned_rows or rows,
                grain_dim_cols=_topn_grain_cols,
                quote_fn=lambda n: _qi("postgresql", n),
                dim_type_map=_subtotal_dim_types,
                decode_jsonb_driver_text=True,
            )
            if _topn_pred is not None:
                where_sql.append(_topn_pred)
            elif _topn_grain_cols:
                # Fail loud rather than emit unconstrained subtotals: a Top-N pivot
                # whose surviving member set cannot be resolved from the detail
                # result must not silently fall back to an all-member grand total.
                logger.warning(
                    "[XMLA-TOPN] could not resolve Top-N member set for grain "
                    "cols=%s (rows=%d); subtotals would be unconstrained",
                    _topn_grain_cols, len(rows),
                )
                return _soap_fault(
                    "Top-N pivot subtotals could not be constrained to the "
                    "ranked member set; refusing to return a grand total that "
                    "may include hidden members.",
                    "Server",
                )

        # Bug-10617: a semi-additive measure is sent bare to every grain query
        # (``subtotal_engine.gateway_measure_agg``), so each subtotal and grand
        # total is the router's own answer at that grain. It is never
        # re-derived here from the detail cells.

        # Bug-6652: ONE grain executor for the single- and multi-hierarchy
        # paths, both run through _gather_bounded (fail-closed labels and
        # resource-limit re-raise unchanged).
        async def _exec_grain(sq: _GrainQuery) -> _GrainResult | None:
            if not sq.sql:
                synthetic = _measureless_all_grain(sq, mdx_measures)
                if synthetic is not None:
                    return synthetic
                logger.error(
                    "Required subtotal query produced no SQL (grain=%s)",
                    sq.level_name,
                )
                _failed_grain_labels.append(sq.level_name)
                return None
            # Bug-10945: a measure the router reports as having no value at
            # this grain (a prior-period figure at a grand total) is left
            # empty here and the grain is asked again for the other measures.
            # Only the router's typed outcome does this; it is raised after
            # binding and every security check, so a persona, column or row
            # refusal -- at this grain or on the retry -- still fails the
            # whole Execute below (Bug-9837).
            undefined: list[str] = []
            current = sq
            try:
                while True:
                    if not current.sql:
                        # Every measure is undefined here and nothing groups
                        # the grain: one row of empty cells.
                        sr = {"columns": [], "rows": [{}]}
                        break
                    try:
                        sr = await _execute_query(
                            model_id=model_id,
                            sql=current.sql,
                            tenant_slug=tenant_slug,
                            jwt_token=jwt_token,
                            protocol=current.protocol,
                            include_hidden=is_technical_view,
                            persona_id=persona_id,
                            caption_dimensions=_caption_dims or None,
                        )
                        break
                    except QueryRouterError as exc:
                        newly = [
                            name for name in exc.undefined_grain_measures
                            if name.casefold() not in {u.casefold() for u in undefined}
                            and name.lower() in measure_canonical
                        ]
                        if not newly:
                            raise
                        undefined.extend(
                            measure_canonical[name.lower()] for name in newly
                        )
                        current = _grain_query_without_measures(
                            sq, undefined,
                            mdx_measures=mdx_measures,
                            measures_meta=measures_meta,
                            measure_canonical=measure_canonical,
                            where_sql_clauses=where_sql,
                            model_slug=model_slug,
                            mathematical_members=_routed_mathematical_members(dax_statement, axis_calc_members),
                        )
                if sr.get("truncated"):
                    raise ValueError("A subtotal requires complete member results.")
                if undefined:
                    logger.info(
                        "[XMLA-SUBTOTAL] grain=%s: no value for %s at this "
                        "grain; cells left empty",
                        sq.level_name, undefined,
                    )
                sr = _with_empty_measures(sr, undefined)
                return _GrainResult(
                    query=sq,
                    columns=sr.get("columns", []),
                    rows=sr.get("rows", []),
                    caption_columns=sr.get("caption_columns") or {},
                )
            except (QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded):
                raise  # Bug-7745: resource limits must propagate fail-closed
            except Exception as exc:
                logger.warning(
                    "Subtotal query failed (grain=%s): %s",
                    sq.level_name, exc,
                )
                _failed_grain_labels.append(sq.level_name)
                return None

        subtotal_results = combined_subtotals
        if subtotal_results is None:
            mathematical_members = _routed_mathematical_members(dax_statement, axis_calc_members)
            try:
                subtotal_queries = _plan_subtotals(grain_inputs, mathematical_members)
            except RollupGrainBudgetExceeded as exc:
                return _subtotal_budget_fault(exc)
            lattice = (
                None if mathematical_members else await _run_lattice(subtotal_queries, grain_inputs)
            )
            if lattice is not None:
                _, subtotal_results = lattice
            else:
                grain_results = await _gather_bounded(
                    [lambda query=query: _exec_grain(query) for query in subtotal_queries],
                    _subtotal_grain_concurrency(),
                )
                if _failed_grain_labels:
                    return _soap_fault(
                        "A required subtotal query failed; no partial result was returned.",
                        "Server",
                    )
                subtotal_results = [result for result in grain_results if result is not None]

        hierarchy_dims = [level.dim_name for hierarchy in all_rollups for level in hierarchy.levels]
        detail_dim_cols = [column for column in columns if column not in hierarchy_dims] + [
            column for column in hierarchy_dims if column in columns
        ]
        detail_result = _GrainResult(
            query=_GrainQuery(
                sql=sql, protocol=protocol, grain_ordinal=0,
                level_name="detail", dim_cols=detail_dim_cols,
            ),
            columns=columns, rows=rows, caption_columns=caption_columns,
        )
        caption_columns = _normalize_grain_caption_columns(detail_result, subtotal_results)
        if _empty_cells is not None:
            _add_missing_totals(detail_result, subtotal_results, _empty_cells)
        if subtotal_info is not None:
            columns, rows = _merge_grain_results(detail_result, subtotal_results, subtotal_info)
        else:
            columns, rows = _merge_multi_hierarchy_results(detail_result, subtotal_results, all_rollups)

    drill_filtered = bool(drilldown_plans) and (
        _plain_domain_statement.contains_subselect or bool(_mdx_extract_where_filters(
            _plain_domain_statement.where_text, dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        ))
    )
    for drilldown_plan in drilldown_plans:
        before_drill = len(rows)
        try:
            rows = _apply_drilldown_member_plan(
                rows, drilldown_plan, filtered=drill_filtered,
                outer_data_type=_dim_type_map_from_meta(dimensions_meta).get(drilldown_plan.outer_dim),
            )
        except ValueError as exc:
            return _soap_fault(str(exc), "Client")
        logger.info(
            "[XMLA-DRILLDOWN] inner=%s outer=%s members=%s complement=%s "
            "rows %d -> %d",
            drilldown_plan.inner.hierarchy_name, drilldown_plan.outer_dim,
            drilldown_plan.members, drilldown_plan.complement,
            before_drill, len(rows),
        )
    if all_rollups and rows:
        for _drill in _member_drills.values():
            _rollup = next(
                (h for h in all_rollups
                 if h.hierarchy_name.lower() == str(_drill.hier_def.get("name", "")).lower()),
                None,
            )
            if _rollup is None:
                continue
            _before = len(rows)
            rows = _apply_hierarchy_drilldown_members(rows, _rollup, _drill)
            logger.info(
                "[XMLA-DRILLDOWN-HIER] hierarchy=%s depth=%d rows %d -> %d",
                _rollup.hierarchy_name, _drill.depth, _before, len(rows),
            )

    axis_aliases = _extract_axis_hierarchy_dimension_aliases(
        dax_statement,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    # Read member domains through the governed Execute funnel, independently
    # of cell rows. Preserve ancestor keys and declared captions.
    from src.dax.mdx_execute import (
        _crossjoin_literal_members,
        _extract_all_member_filters,
        _flat_axis_level_identity,
        _hierarchy_level_dims,
        crossjoin_axis_domains,
        has_crossjoin_axis,
    )
    axis_member_rows: dict[str, list[dict[str, Any]]] = {}
    axis_member_caption_columns: dict[str, dict[str, str]] = {}
    parsed_axes = _parse_mdx_without_comments(dax_statement)
    if not all_rollups:
        unscoped = not parsed_axes.where_text and not parsed_axes.contains_subselect
        include_standalone_members = (
            ranked_crossjoin_members is not None
            and any(calc.dim_name.casefold() in ("", "measures") for calc in axis_calc_members)
            and has_crossjoin_axis(*(axis.raw_expr for axis in parsed_axes.axes))
        )
        try:
            for axis in parsed_axes.axes:
                domains = crossjoin_axis_domains(
                    axis.raw_expr, ranked_crossjoin_members, calc_members=axis_calc_members,
                    include_standalone_members=include_standalone_members,
                ) if ranked_crossjoin_members is not None else {}
                if not domains and unscoped:
                    domains = crossjoin_axis_domains(axis.raw_expr)
                if (axis.non_empty and not axis_calc_members
                        and ranked_crossjoin_members is not None and ranked_non_empty_positions is None
                        and not any(
                            domain.hierarchy_order
                            or any(member not in ranked_crossjoin_members for member in domain.members)
                            for domain in domains.values()
                        )):
                    # Model measures cannot fill cells absent from the governed
                    # result. Skip expansion where it would only add empty positions.
                    continue
                if domains and ranked_crossjoin_members is not None and result.get("truncated"):
                    raise ValueError("A ranked report requires complete cell rows.")
                for hier, domain in domains.items():
                    if (
                        domain.calculated_names
                        or any(path is not None for path in domain.calculated_paths)
                        or hier in axis_member_rows
                    ):
                        continue
                    # The existing axis alias owner resolves the requested level.
                    names = [s.text for s in parse_mdx_expression(hier).nodes[0].segments]
                    alias = names[0]
                    dimension = axis_aliases.get(alias, alias)
                    level_name, _, multi, _ = _flat_axis_level_identity(
                        hier, alias, _extract_all_member_filters(axis.raw_expr).get(hier), dimensions_meta, hierarchy_defs,
                        axis_expression=axis.raw_expr,
                    )
                    key_dims = _hierarchy_level_dims(hier, level_name, dimensions_meta, hierarchy_defs) if multi else [dimension]
                    if not key_dims or any(not key or key not in dim_names for key in key_dims):
                        raise ValueError("Plain CrossJoin members require resolved declared level keys.")
                    hierarchy_dims = set(key_dims) | set(hierarchy_level_dim_map.get(names[1].casefold(), {}).values())
                    filters = _member_domain_filters(subselect_member_filters or {}, hierarchy_dims)
                    selection_filters = {}
                    subcube_restricts_hierarchy = bool(filters)
                    if domain.members:
                        selection_filters = _mdx_extract_axis_member_filters(
                            _as_set(domain.members), dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        )
                        _merge_mdx_member_filter_scope(
                            filters, selection_filters, context="ranked CrossJoin member domain",
                        )
                    context = await _read_member_domain(key_dims, filters, result, caption_dimension=dimension)
                    if domain.standalone_literal:
                        # Prove the written identities before a subcube on
                        # this same hierarchy can legitimately exclude them.
                        selection = context
                        if subcube_restricts_hierarchy:
                            selection = await _read_member_domain(
                                key_dims, selection_filters, result, caption_dimension=dimension,
                            )
                        selected_rows = normalize_declared_member_rows(
                            selection["columns"], selection["rows"], dimensions_meta,
                        )
                        _crossjoin_literal_members([
                            {"uname": canonical_member_uname(
                                hier, level_name, [member[key] for key in key_dims], is_multi_level=multi,
                            )}
                            for member in selected_rows
                        ], domain, require_all=True)
                    _, context_rows, _, context_captions = _alias_result_dimensions_for_hierarchy_axes(
                        columns=context["columns"], rows=context["rows"], dimensions_meta=dimensions_meta,
                        alias_to_source={alias: dimension}, caption_columns=context.get("caption_columns") or {},
                        measures_meta=measures_meta,
                    )
                    axis_member_rows[hier] = context_rows
                    axis_member_caption_columns[hier] = context_captions
        except QueryRouterError as exc:
            return _router_error_fault(exc)
        except (ValueError, QueryByteCeilingExceeded, GatewayQueryRateLimitExceeded) as exc:
            return _soap_fault(str(exc), "Client")
    # Bug-9856: a hierarchy served by the rollup path renders from its LEVEL
    # columns (``_build_subtotal_row_members``); the flat alias only exists for
    # the non-rollup ``[H].[H].[Level].Members`` shape. Left in place, the alias
    # column survives as a stray flat dimension on the rollup response, the
    # builder takes the Bug-3618 mirror shape and the cell ordinals no longer
    # index the axis (0,4,8 for three tuples). Drop aliases the rollups own.
    if all_rollups:
        _rollup_owned = {
            lvl.dim_name for h in all_rollups for lvl in h.levels
        }
        axis_aliases = {
            alias: source for alias, source in axis_aliases.items()
            if source not in _rollup_owned
        }
    _rows_before_alias = rows
    _columns_before_alias = columns
    columns, rows, dimensions_meta, caption_columns = _alias_result_dimensions_for_hierarchy_axes(
        columns=columns,
        rows=rows,
        dimensions_meta=dimensions_meta,
        alias_to_source=axis_aliases,
        caption_columns=caption_columns,
        measures_meta=measures_meta,
    )
    rows = normalize_declared_member_rows(columns, rows, dimensions_meta, axis_aliases)
    for _axis_name, _axis_rows in list(axis_member_rows.items()):
        _axis_columns = list(dict.fromkeys(key for row in _axis_rows for key in row))
        axis_member_rows[_axis_name] = normalize_declared_member_rows(
            _axis_columns, _axis_rows, dimensions_meta, axis_aliases,
        )
    if relative_peer_rows is not None:
        _peer_columns = list(dict.fromkeys(key for row in relative_peer_rows for key in row))
        relative_peer_rows = normalize_declared_member_rows(
            _peer_columns, relative_peer_rows, dimensions_meta, axis_aliases,
        )
    for _index_name, (_index_dims, _index_rows) in list(level_peer_contexts.items()):
        _peer_columns = list(dict.fromkeys(key for row in _index_rows for key in row))
        level_peer_contexts[_index_name] = (
            _index_dims, normalize_declared_member_rows(
                _peer_columns, _index_rows, dimensions_meta, axis_aliases,
            ),
        )
    # Relative peer values use the same declared result aliases as the display
    # rows, or the evaluator would look for the alias column in rows that only
    # carry the source level.
    if relative_peer_rows is _rows_before_alias:
        relative_peer_rows = rows
    elif relative_peer_rows is not None and axis_aliases:
        _, relative_peer_rows, _, _ = _alias_result_dimensions_for_hierarchy_axes(
            columns=list(dict.fromkeys(key for row in relative_peer_rows for key in row)),
            rows=relative_peer_rows, dimensions_meta=dimensions_meta,
            alias_to_source=axis_aliases, caption_columns=caption_columns,
            measures_meta=measures_meta,
        )
    # Index peer coordinates use the same declared result aliases as display
    # rows. Otherwise a hierarchy axis and its source level would partition
    # identical governed coordinates under different column names.
    for _peer_name, (_peer_dims, _peer_rows) in list(level_peer_contexts.items()):
        _peer_columns = list(dict.fromkeys(key for row in _peer_rows for key in row))
        _, _peer_rows, _, _ = _alias_result_dimensions_for_hierarchy_axes(
            columns=_peer_columns, rows=_peer_rows, dimensions_meta=dimensions_meta,
            alias_to_source=axis_aliases, caption_columns=caption_columns,
            measures_meta=measures_meta,
        )
        level_peer_contexts[_peer_name] = (
            list(dict.fromkeys(_peer_dims + [alias for alias, source in axis_aliases.items() if source in _peer_dims])),
            _peer_rows,
        )
    # A member sequence names the column it orders. When that column is shown
    # under its hierarchy alias, the sequence follows it to the alias.
    for _sequence_key, (_sequence_dim, _sequence) in list(relative_member_sequences.items()):
        _shown_as = next(
            (alias for alias, source in axis_aliases.items()
             if source == _sequence_dim and alias in columns and _sequence_dim not in columns),
            None,
        )
        if _shown_as:
            relative_member_sequences[_sequence_key] = (_shown_as, _sequence)
    # F-002-13: a pivot that mixes a real measure with an info/trust measure
    # (e.g. [Measures].[Sales] and [Measures].[Last Refreshed]) cannot resolve
    # the info measure via the SQL router — it is not a real column, so the
    # mixed query ran the SQL for the real measure and left the info column
    # blank with no warning. Post-join the constant trust value onto every
    # result row so the column is populated (the info-only case is still
    # short-circuited above by _maybe_resolve_info_measures).
    info_refs = _referenced_info_measures(dax_statement)

    # Bug-8381 [silent wrong numbers]: EVERY post-joined constant below is
    # written by keying a row column on a NAME. If the router already returned a
    # column of that name, the write DESTROYS it on every row. One guard, run
    # once, before any of the three writers (info measures, KPI goal, KPI
    # status) touches ``rows`` -- so it sees the router's columns and not our
    # own additions, and so a new constant writer added later inherits it.
    #
    # ``columns`` is the authoritative answer to "what did this query actually
    # project?": it needs no re-derivation of the axis/slicer dimension set and
    # it covers every column source, not just the ones a detector knows to look
    # for. The earlier collision guards compare only against MEASURE names, and
    # a support member is deliberately dropped from SQL resolution, so any
    # same-named column coming back from the router belongs to something else --
    # a dimension, an attribute, a caption. There is no correct value to put in
    # one column for both, so refuse rather than overwrite.
    def _const_column_collision(const_name: str) -> str | None:
        target = const_name.strip().lower()
        for existing in (*columns, *_columns_before_alias):
            if str(existing).strip().lower() == target:
                return str(existing)
        return None

    for _const_name in (
        list(info_refs) + list(kpi_goal_consts) + list(evaluated_members)
    ):
        _clash = _const_column_collision(_const_name)
        if _clash is not None:
            return _soap_fault(
                f"Constant member '{_const_name}' collides with the column "
                f"'{_clash}' this query already returns (a dimension or "
                "attribute of the same name). The constant would overwrite that "
                "column on every row. Rename the KPI or the dimension, or query "
                "them separately.",
                "Client",
            )

    if info_refs:
        info_vals = await _fetch_trust_values(model_id, tenant_slug, jwt_token)
        for internal in info_refs:
            if internal not in columns:
                columns = list(columns) + [internal]
            const_val = info_vals.get(internal, "")
            for r in rows:
                r[internal] = const_val
        measures_meta = measures_meta + [
            m for m in _build_trust_info_measures()
            if m.get("name") in info_refs
        ]

    # Bug-6888: post-join static KPI goal constants (same contract as the info
    # measures above — the member was dropped from SQL resolution and its
    # constant value fills the column on every row).
    if kpi_goal_consts:
        for _support, _goal_raw in kpi_goal_consts.items():
            if _support not in columns:
                columns = list(columns) + [_support]
            for r in rows:
                r[_support] = _goal_raw

    if evaluated_members:
        columns = list(columns) + list(evaluated_members)
        if not kpi_axis_dimensions:
            rows = rows or [{}]
            for row in rows:
                row.update(evaluated_kpi_cells)
        else:
            try:
                coordinate_dimensions = list(dict.fromkeys([
                    *kpi_axis_dimensions,
                    *(level.dim_name for h in all_rollups for level in h.levels),
                    *(dimension for path in _plain_crossjoin_level_paths(
                        parsed_axes, _calculation_dimensions_meta, hierarchy_defs,
                    ) for dimension in path),
                ]))
                axis_scope = []
                if all_rollups and rows:
                    if _subtotal_label_filters or _subtotal_topn or _subtotal_val_filter:
                        raise ValueError("The filtered KPI subtotal has no exact report filter equivalent.")
                    # The rollup carrier includes the explicitly selected axis
                    # population even at (All), where no leaf key is present.
                    axis_scope = _translate_kpi_slicer_filters(_grain_axis_filters, dimensions_meta)
                # Axis aliases keep the underlying key in the row. Require
                # the original projection before reading a same-named alias.
                if rows and not set(coordinate_dimensions).issubset(_columns_before_alias):
                    raise ValueError("One or more KPI axis coordinates are unavailable.")
                coordinate_columns = {
                    dimension: dimension if dimension in columns else next(
                        (alias for alias, source in axis_aliases.items() if source == dimension and alias in columns),
                        dimension,
                    )
                    for dimension in coordinate_dimensions
                }
                cells_by_coordinate = {}
                row_coordinates = []
                for row in rows:
                    coordinate = {}
                    for dim, column in coordinate_columns.items():
                        if not row_grain_requires_dimension(row, dim, all_rollups):
                            continue
                        if column not in row:
                            raise ValueError("One or more KPI axis coordinates are unavailable.")
                        coordinate[dim] = [row[column]]
                    key = tuple((dim, member_key_identity(value[0])) for dim, value in coordinate.items())
                    row_coordinates.append(key)
                    if key not in cells_by_coordinate:
                        cells_by_coordinate[key] = kpi_filters + axis_scope + _translate_kpi_slicer_filters(
                            coordinate, dimensions_meta, member_coordinates=True,
                        )
                values = await _gather_bounded([
                    lambda filters=filters: evaluate_native_cells(filters)
                    for filters in cells_by_coordinate.values()
                ], _subtotal_grain_concurrency())
                evaluated = dict(zip(cells_by_coordinate, values))
                for row, key in zip(rows, row_coordinates):
                    row.update(evaluated[key])
            except ValueError as exc:
                return _soap_fault(str(exc), "Client")
            except Exception as exc:
                return _xmla_request_error(exc)
    measures_meta = measures_meta + native_support_measures

    catalog_name = catalog or tenant_slug

    calculation_frame.result = {**result, "columns": columns, "rows": rows, "caption_columns": caption_columns}
    calculation_frame.result_dimensions_meta = dimensions_meta
    calculation_frame.axis_aliases = axis_aliases
    if axis_calc_members:
        calculation_frame.dim_cols, _ = classify_result_columns(
            columns, rows, measures_meta, dimensions_meta, caption_columns,
            axis_aliases=axis_aliases, hierarchy_defs=hierarchy_defs,
            calculated_measures=[calc.name for calc in _routed_mathematical_members(dax_statement, axis_calc_members)],
        )
    try:
        await _prepare_calculation_context(calculation_frame, prepare_peers=False)
    except Exception as exc:
        return _xmla_request_error(exc)
    requery_results = calculation_frame.requery_results or None
    denom_requery_results = calculation_frame.denom_requery_results or None

    # F-002-10: the CubeInfo LastDataUpdate must reflect the model's real data
    # refresh time (trust_meta.last_refreshed_at), not a static system config
    # stamp, so Excel / Power BI do not treat stale (aggregate-served) pivots as
    # fresh. A trust-lookup failure degrades to the system stamp (best effort).
    _last_data_update = await _cube_last_data_update(
        model_id, tenant_slug, jwt_token,
    )

    # Use MDDataSet format (required by MSOLAP/Excel for Execute responses)
    try:
        xml_body = build_real_execute_response(
            mdx=response_statement,
            catalog=response_cube or catalog_name,
            columns=columns,
            rows=rows,
            measures_meta=measures_meta,
            dimensions_meta=dimensions_meta,
            axis_format=properties.get("AxisFormat", ""),
            client_app_name=properties.get("SspropInitAppName", ""),
            subtotal_hierarchy=subtotal_info,
            requery_results=requery_results,
            subtotal_hierarchies=all_rollups if all_rollups and len(all_rollups) > 1 else None,
            hierarchy_defs=hierarchy_defs,
            denom_requery_results=denom_requery_results,
            last_data_update=_last_data_update,
            last_deployed_at=await _cube_last_deployed_at(
                model_id, tenant_slug, jwt_token,
            ),
            requested_rollups=requested_rollups,
            flat_drilldowns=drilldown_plans,
            include_hidden_metadata=is_technical_view,
            member_name_to_wire=member_name_to_wire,
            verified_members=verified_members,
            member_only_probe=_set_member_probe,
            cell_errors=_undefined_reasons or None,
            caption_columns=caption_columns,
            axis_aliases=axis_aliases,
            relative_member_sequences=relative_member_sequences,
            relative_peer_rows=relative_peer_rows,
            level_peer_contexts=level_peer_contexts,
            axis_member_rows=axis_member_rows,
            member_rows_normalized=True,
            axis_member_caption_columns=axis_member_caption_columns,
            prune_non_empty=not defer_non_empty,
            calculated_members=axis_calc_members,
            calculation_axis_dimensions=(calculation_frame.row_axis_dims, calculation_frame.col_axis_dims),
            calculation_level_dims=calculation_level_dims,
            ranked_crossjoin_members=ranked_crossjoin_members,
            ranked_non_empty_positions=ranked_non_empty_positions,
        )
    except ValueError as exc:
        logger.warning("Execute response build failed: %s", exc)
        return _soap_fault(str(exc), "Client")
    # Execute response body not logged by default — may contain tabular
    # query results. Summary only; set DEBUG_XMLA_RAW=1 to dump the body.
    if os.environ.get("DEBUG_XMLA_RAW") == "1":
        logger.debug(
            "xmla execute response: columns=%r rows=%d body=%r",
            columns,
            len(rows),
            xml_body[:12000],
        )
    else:
        logger.debug("xmla execute response: columns=%r rows=%d", columns, len(rows))

    return _soap_response(
        f'<tns:ExecuteResponse>{xml_body}</tns:ExecuteResponse>',
        session_id=session_id,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Deep-review B4: the physical slug is remembered at the AUTHORITATIVE
# resolution (qualified name or UUID), so the follow-up slug lookup never
# has to recover it from a second listing, and a client-facing identity can
# never stand in for it. Bounded: model ids are few per tenant.
# Per replica, at most _SLUG_CACHE_MAX hints. Restart clears them. Live
# catalogue resolution owns the mapping and refreshes it across tenants.
_SLUG_BY_MODEL_ID: dict[str, str] = {}
_SLUG_CACHE_MAX = 4096


def _remember_model_slug(model_id: str, model: dict[str, Any]) -> None:
    slug = model.get("slug")
    if model_id and slug:
        if len(_SLUG_BY_MODEL_ID) >= _SLUG_CACHE_MAX:
            _SLUG_BY_MODEL_ID.clear()
        _SLUG_BY_MODEL_ID[str(model_id)] = str(slug)


async def _resolve_model_slug(
    catalog: str,
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
) -> str:
    """Return the physical table name from resolved model metadata.

    The connection catalogue is a qualified identity or a model id, never a
    substitute for the table name. Resolution remembers the slug before Execute
    reaches this lookup; an unavailable slug must fault rather than enter SQL.
    """
    if not model_id:
        return catalog or ""
    remembered = _SLUG_BY_MODEL_ID.get(str(model_id))
    if remembered:
        return remembered
    models: list[dict[str, Any]] | None = None
    try:
        models = await list_all_models_for_tenant(tenant_slug, jwt_token)
    except Exception as exc:
        logger.warning(
            "Model slug lookup failed for catalog '%s': %s", catalog, exc,
        )
    for model in models or []:
        if str(model.get("id", "")) == str(model_id):
            slug = model.get("slug")
            if slug:
                return str(slug)
            break
    raise ModelSlugUnresolvedError(catalog)


def _unknown_catalog_fault(
    catalog: str, tenant_slug: str, *, status_code: int = 200,
) -> Response:
    """Use the existing unknown-catalogue fault with reconnection guidance."""
    return _soap_fault(
        f"Catalog {(catalog or tenant_slug)!r} not found for tenant {tenant_slug!r}. "
        "Reconnect with the qualified catalogue name shown in the catalogue list "
        "(tenant__project__model, followed by __persona and/or __fact_group for a view) "
        "or with the model id.",
        "Client",
        status_code=status_code,
    )


class ModelSlugUnresolvedError(Exception):
    """The physical model slug for a qualified catalog could not be resolved."""

    def __init__(self, catalog: str):
        super().__init__(f"model slug unresolved for catalog {catalog!r}")
        self.catalog = catalog


async def _resolve_model_id(
    catalog: str,
    tenant_slug: str,
    jwt_token: str,
) -> tuple[Optional[str], str, Optional[dict[str, Any]], Optional[str]]:
    """
    Resolve a catalog name to a ``(model_id, project_id, persona,
    deployed_version_id)`` tuple.

    The catalog name is one of:
    - ``<uuid>`` — direct model id (persona is always None).
    - ``<tenant>__<project>__<model>[__<persona>[__<fact group>]]`` — the
      qualified name built from slugs.
    A persona view returns the full persona dict from model-service. Bare model
    slugs, ``<model>_<persona>`` names and display names do not resolve.

    Bug-7959: ``deployed_version_id`` is returned so callers can pin
    catalogue metadata (effective descriptions) to the deployed snapshot.

    Returns ``(None, "", None, None)`` when the catalog cannot be matched.
    """
    xmla_catalog_fact_group.set(None)
    if not catalog:
        return None, "", None, None

    is_uuid = bool(re.match(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        catalog,
        re.IGNORECASE,
    ))

    try:
        models = await list_all_models_for_tenant(tenant_slug, jwt_token)
    except Exception as exc:
        # Bug-11420: a failed listing says nothing about whether the catalog
        # exists. Answer it as unavailable (retryable), never as unknown.
        logger.warning("Model lookup failed for catalog '%s': %s", catalog, exc)
        raise XmlaMetadataUnavailableError(
            f"the model listing could not be read for catalog {catalog!r}") from exc
    # Bug-11420: the listing drops a project it could not read. A name that
    # resolves uniquely over the rest may belong to, or collide with, a model
    # in the dropped project, so a named lookup over a partial list is refused
    # as unavailable — the rule JDBC already applies (Bug-9218).
    failed_projects = getattr(models, "failed_projects", ())
    listing_incomplete = bool(failed_projects)

    scope = xmla_query_scope.get()
    if scope:
        selected_models = {
            scope.get("model_id"), *scope.get("model_personas", {}), *scope.get("model_fact_groups", {}),
        }
        xmla_query_scope.set({
            **scope,
            "deployed_versions": {
                str(m["id"]): str(m["deployed_version_id"])
                for m in models if str(m["id"]) in selected_models and m.get("deployed_version_id")
            },
        })

    def _dvid(model: dict) -> Optional[str]:
        vid = model.get("deployed_version_id")
        return str(vid) if vid else None

    if is_uuid:
        # Validate the UUID matches a *deployed* model (list_all_models_for_tenant
        # filters undeployed). If it doesn't appear in the deployed list, refuse.
        for model in models:
            if str(model["id"]).lower() == catalog.lower():
                _remember_model_slug(catalog, model)
                return catalog, str(model.get("project_id", "")), None, _dvid(model)
        if listing_incomplete:
            raise XmlaMetadataUnavailableError(
                f"the model listing is incomplete for catalog {catalog!r}")
        return None, "", None, None

    lc = catalog.lower()

    # Bug-11578: every catalogue of a failed project starts with that
    # project's qualified prefix. A qualified name outside every such prefix
    # cannot belong to a failed project, so it still resolves over the
    # projects that listed; a name that could fall inside one stays refused.
    # Prefixes are compared whole, so a slug that itself contains the
    # separator is covered.
    if any(
        lc.startswith(
            build_catalog_name(tenant_slug, slug, "").lower() + CATALOG_PART_SEPARATOR
        )
        for slug in failed_projects
    ):
        raise XmlaMetadataUnavailableError(
            f"the model listing is incomplete for catalog {catalog!r}")

    # Bug-9825: the qualified name first — tenant, project, model, and the
    # persona and fact group for a view. Matched by rebuilding each accessible
    # model's names rather than by splitting the string, because a slug may
    # itself contain the separator and splitting would guess wrong. For the
    # same reason one name can fit a whole model and a view of another model:
    # every model is tried and the name is served only when exactly one target
    # fits. Nothing is chosen by list order.
    targets: list[tuple[dict, Optional[dict], Optional[dict]]] = []
    for model in models:
        m_slug = model.get("slug") or model.get("display_name") or str(model["id"])
        mid = str(model["id"])
        pid = str(model.get("project_id", ""))
        expected = build_catalog_name(
            tenant_slug, model.get("project_slug") or "", m_slug,
        )
        if expected.lower() == lc:
            targets.append((model, None, None))
            continue
        # A persona view of this model. Only look up personas when the
        # unqualified part matches, so this stays one extra call at most rather
        # than a fan-out across the tenant.
        if not lc.startswith(expected.lower() + CATALOG_PART_SEPARATOR):
            continue
        # This model may hold the named view. A lookup that fails leaves that
        # unknown, and an unknown possible match must not let another target
        # be served as the only one: the request is answered as unavailable.
        try:
            generation = model_cache_generation(model)
            personas = await get_model_personas(
                mid, tenant_slug, jwt_token, project_id=pid,
                **({"security_epoch": model["security_epoch"]} if generation else {}),
            )
            views = await get_model_fact_group_views(
                mid, tenant_slug, jwt_token, personas, _dvid(model) or "",
                **({"model_generation": generation} if generation else {}),
            )
            resolved_views = _resolved_catalogue_views.get()
            if resolved_views is not None:
                resolved_views[(mid, _dvid(model) or "", *generation)] = (personas, views)
        except Exception as exc:
            logger.warning("View lookup failed for model %s: %s", mid, exc)
            raise XmlaMetadataUnavailableError(
                f"the views of model {mid} could not be read for catalog {catalog!r}") from exc
        targets += [
            (model, persona, group) for persona, group, _label in catalog_views(personas, views)
            if (persona or group) and build_catalog_name(
                tenant_slug, model.get("project_slug") or "", m_slug,
                persona["slug"] if persona else "", group["slug"] if group else "",
            ).lower() == lc
        ]
    if len(targets) > 1:
        raise AmbiguousCatalogError(catalog, [
            " ".join(filter(None, (
                len({str(m["id"]) for m, _p, _g in targets}) > 1 and f"model {m.get('slug') or m['id']}",
                p and f"persona {p['slug']}", g and f"fact group {g['slug']}")))
            for m, p, g in targets
        ], views=True)
    if targets:
        model, persona, group = targets[0]
        xmla_catalog_fact_group.set(group["id"] if group else None)
        _remember_model_slug(str(model["id"]), model)
        return str(model["id"]), str(model.get("project_id", "")), persona, _dvid(model)
    # Catalogue emulation accepts only qualified names or ids (constitution
    # 1.6a). Do not reinterpret an unmatched name as a bare slug or persona.
    return None, "", None, None


def _persona_includes_hidden(persona: Optional[dict[str, Any]]) -> bool:
    """True when the resolved persona carries includes_hidden_columns.

    Phase 8 persona-as-catalog — replaces the old _catalog_is_technical
    check. A None persona (business base) never includes hidden columns.
    """
    return bool(persona and persona.get("includes_hidden_columns"))


def _measures_from_field_surface(
    measures: list[dict[str, Any]], surface: dict[str, Any],
) -> list[dict[str, Any]]:
    hidden = surface.get("catalogue_hidden_measures", ())
    expressions = surface.get("measure_expressions", {})
    result = []
    for measure in measures:
        measure_id = str(measure.get("id"))
        if measure_id in surface["measures"]:
            expression = expressions.get(measure_id)
            result.append({
                **measure,
                "is_hidden": measure_id in hidden,
                "expression": expression,
                "calculated_expression": expression,
            })
    return result


class _TrustMetadataUnavailable(XmlaMetadataUnavailableError):
    """The values requested by an XMLA info measure could not be read."""


def _trust_metadata_unavailable_fault() -> Response:
    return _metadata_unavailable_fault(
        "Model information (last refreshed, source system or owner) is temporarily "
        "unavailable. Retry the request.",
    )


async def _cube_last_data_update(
    model_id: str | None, tenant_slug: str, jwt_token: str,
) -> str:
    """CubeInfo ``LastDataUpdate`` for an Execute response (F-002-10).

    The model's real refresh time, the same value MDSCHEMA_CUBES reports
    (Bug-10154). A trust-lookup failure degrades to "" -- the system stamp.
    """
    try:
        if model_id:
            trust_vals = await _fetch_trust_values(model_id, tenant_slug, jwt_token)
            return trust_vals.get("_info_last_refreshed", "") or ""
    except Exception as exc:
        logger.warning("CubeInfo last-refresh lookup failed: %s", exc)
    return ""


async def _cube_last_deployed_at(
    model_id: str | None, tenant_slug: str, jwt_token: str,
) -> str:
    """The deployment time behind CubeInfo ``LastSchemaUpdate`` (Bug-19606)."""
    try:
        if model_id:
            trust_vals = await _fetch_trust_values(model_id, tenant_slug, jwt_token)
            return trust_vals.get("last_deployed_at", "") or ""
    except Exception as exc:
        logger.warning("CubeInfo deployment-time lookup failed: %s", exc)
    return ""


async def _fetch_trust_values(
    model_id: str, tenant_slug: str, jwt_token: str
) -> dict[str, str]:
    """Fetch the model's trust metadata (freshness / source / owner) and
    return a dict keyed by info-measure internal name.

    Phase 5 of the semantic-layer plan — the same trust_meta pipeline
    that feeds column footers is reused to fill the cell values for
    `[Measures].[Last Refreshed]`, `[Measures].[Source System]` and
    `[Measures].[Owner]`.
    """
    try:
        models = await asyncio.wait_for(
            list_all_models_for_tenant(tenant_slug, jwt_token),
            timeout=_XMLA_TRUST_LOOKUP_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("XMLA model information could not be read for model %s: %s", model_id, exc)
        raise _TrustMetadataUnavailable from exc
    for m in models:
        if str(m.get("id", "")) != str(model_id):
            continue
        trust = model_trust(m)
        return {
            **{internal: str(trust.get(trust_key) or "")
               for internal, trust_key in _INFO_MEASURES.items()},
            "last_deployed_at": str(trust["last_deployed_at"] or ""),
        }
    raise _TrustMetadataUnavailable




def _statement_measure_names(mdx: str, *, include_bare: bool = False) -> list[str]:
    """Every ``[Measures].[name]`` the statement mentions, in text order.

    Bug-8721 (L18): read from the MDX parser — axes, slicer, subselects and
    WITH bodies (including single-quoted bodies and StrToMember strings) — so a
    name inside a caption, a comment or other quoted data is not a reference.
    """
    names: list[str] = []
    for ref in statement_references(mdx):
        segs = ref.node.segments
        if (
            ref.node.kind == "ref" and len(segs) >= 2
            and segs[0].kind == "name" and segs[0].text.lower() == "measures"
            and (segs[1].kind == "name" or (include_bare and segs[1].kind == "ident"))
        ):
            names.append(segs[1].text)
    return names


def _referenced_info_measures(mdx: str) -> list[str]:
    """Return the internal names of info/trust measures referenced in *mdx*,
    in order of first appearance with duplicates removed.

    Accepts both internal names (`_info_last_refreshed`) and display names
    (`Last Refreshed`) so either MDX form is recognised (F-002-13).
    """
    if not mdx:
        return []
    found: list[str] = []
    for ref in _statement_measure_names(mdx):
        ref_lower = ref.lower()
        internal: str | None = None
        if ref_lower in _INFO_MEASURES:
            internal = ref_lower
        elif ref_lower in _INFO_DISPLAY_TO_INTERNAL:
            internal = _INFO_DISPLAY_TO_INTERNAL[ref_lower]
        if internal and internal not in found:
            found.append(internal)
    return found


async def _maybe_resolve_info_measures(
    mdx: str, model_id: str, tenant_slug: str, jwt_token: str
) -> Optional[tuple[list, list]]:
    """Return (col_names, rows) when the MDX statement only references
    synthetic info measures, otherwise None so the caller can fall back
    to the normal SQL router path.

    Returns columns as list[str] and rows as list[dict] so the result is
    compatible with build_real_execute_response directly.

    Accepts both internal names (_info_last_refreshed) and display names
    (Last Refreshed) so Excel MSOLAP clients using either form are handled.
    """
    if not mdx or not model_id:
        return None

    # Display-name → internal-name for caption-style MDX references (Bug-121)
    _display_to_internal = _INFO_DISPLAY_TO_INTERNAL

    measure_refs = _statement_measure_names(mdx)
    if measure_refs:
        referenced_internals: list[str] = []
        for ref in measure_refs:
            ref_lower = ref.lower()
            if ref_lower in _INFO_MEASURES:
                referenced_internals.append(ref_lower)
            elif ref_lower in _display_to_internal:
                referenced_internals.append(_display_to_internal[ref_lower])
            else:
                return None  # mixed query with real measures — fall back to SQL router
    else:
        # Bracket notation absent: an internal info-measure name written bare
        # (``_info_last_refreshed`` or ``[Measures]._info_last_refreshed``).
        bare = {
            (ref.node.segments[-1].text if ref.node.kind == "ref" else ref.node.name).lower()
            for ref in statement_references(mdx)
            if ref.node.kind == "name"
            or (ref.node.segments and ref.node.segments[-1].kind == "ident")
        }
        referenced_internals = [k for k in _INFO_MEASURES if k in bare]
        if not referenced_internals:
            return None

    values = await _fetch_trust_values(model_id, tenant_slug, jwt_token)
    col_names = list(dict.fromkeys(referenced_internals))  # deduplicate, preserve order
    row_dict = {internal: values.get(internal, "") for internal in col_names}
    return col_names, [row_dict]


def _reject_unrepresentable_kpi_range_unions(
    where_expr: str,
    where_filters: dict[str, list[str]],
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
) -> None:
    """Reject KPI range unions that cannot be represented by one filter.

    ``_mdx_extract_where_filters`` intentionally gives a range precedence over
    ordinary members on the same dimension for the general SQL path.  That is
    not safe for governed KPI translation: a range plus another member is an
    OR-shaped slicer, while the batch API receives separate predicates and
    evaluates them as AND.  Two ranges have the same ambiguity.  Keep the
    general extractor unchanged and inspect the raw KPI slicer here, refusing
    only the shapes that would otherwise change the requested set.
    """
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    range_dimensions = {
        str(dimension).casefold()
        for dimension, values in where_filters.items()
        if any(str(value).startswith(_RANGE_PREFIX) for value in values)
    }
    if not range_dimensions:
        return

    range_spans: list[tuple[str, tuple[int, int]]] = []
    matched_ranges: dict[str, int] = {}
    parsed_expressions = embedded_expressions(
        where_expr,
        include_single_quoted_bodies=False,
        require_valid_embedded=True,
        rebase_spans=True,
    )
    range_pairs = [
        pair
        for parsed in parsed_expressions
        for pair in _member_range_pairs(parsed.nodes)
    ]
    for left, right in range_pairs:
        left_window = _range_left_window(left.segments)
        right_window = _keys_or_caption_window(
            right.segments, 0, need_names=3, greedy=True,
        )
        if left_window is None or right_window is None:
            continue
        left_names, _left_member, _left_end = left_window
        _right_names, _right_member, _right_end = right_window
        target = _resolve_hierarchy_dimension_name(
            dim_name=left_names[0].strip(),
            hierarchy_name=left_names[1].strip(),
            level_name=left_names[2].strip(),
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if target is None:
            continue
        target_key = str(target).casefold()
        if target_key not in range_dimensions:
            continue
        range_spans.append((target_key, (left.start, right.end)))
        matched_ranges[target_key] = matched_ranges.get(target_key, 0) + 1

    for dimension, values in where_filters.items():
        range_count = sum(
            1 for value in values if str(value).startswith(_RANGE_PREFIX)
        )
        if range_count > 1 or matched_ranges.get(str(dimension).casefold(), 0) > 1:
            raise ValueError(
                f"KPI slicer range union for dimension '{dimension}' has no "
                "single request-level filter equivalent; refusing to evaluate "
                "an unsliced KPI."
            )

    if not range_spans:
        return
    for span, dim, hierarchy, level, ref in _iter_member_references(
        where_expr,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    ):
        if dim.strip().casefold() == "measures":
            continue
        resolved = _resolve_audited_member_dimension(
            dim, hierarchy, level, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        target_key = str(resolved).casefold() if resolved else ""
        if (
            target_key in range_dimensions
            and not any(
                range_dimension == target_key
                and range_span[0] <= span[0]
                and span[1] <= range_span[1]
                for range_dimension, range_span in range_spans
            )
        ):
            raise ValueError(
                f"KPI slicer range union for dimension '{ref}' has no "
                "single request-level filter equivalent; refusing to evaluate "
                "an unsliced KPI."
            )


def _validate_kpi_slicer(
    where_expr: str,
    where_filters: dict[str, list[str]],
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
    subselect_axis: bool = False,
) -> None:
    """Refuse selections that have no exact request-level filter equivalent."""
    _check_unsupported_mdx_constructs(
        where_expr, "KPI slicer", allow_range=True,
    )
    parsed_slicer = parse_mdx_expression(where_expr)
    if any(
        node.kind == "call"
        and node.name.casefold() in {"strtoset", "strtomember", "strtotuple"}
        for node in parsed_slicer.walk()
    ):
        raise ValueError(
            "Dynamic STRTOSET/STRTOMEMBER KPI slicers have no request-level "
            "filter equivalent; refusing to evaluate an unsliced KPI."
        )
    if any(node.kind == "param" for node in parsed_slicer.walk()):
        raise ValueError(
            "Parameterized KPI slicers have no request-level filter "
            "equivalent; refusing to evaluate an unsliced KPI."
        )
    if subselect_axis and (
        not where_filters or any(_measure_ref_name(node) for node in parsed_slicer.walk())
    ):
        raise ValueError("The KPI subselect axis has no supported filter equivalent.")
    allowed_calls = set() if subselect_axis else {
        "kpivalue", "kpigoal", "kpistatus", "kpitrend",
    }
    if parsed_slicer.has_error or any(
        node.kind in {"access", "error", "name", "op"}
        or (node.kind == "call" and node.name.casefold() not in allowed_calls)
        or (node.kind == "ref" and not _measure_ref_name(node) and any(
            segment.kind == "ident" for segment in node.segments
        ))
        for node in parsed_slicer.walk()
    ):
        raise ValueError("The KPI selection has no supported filter equivalent.")
    for node in parsed_slicer.walk():
        if node.kind != "set" or not all(
            len(member) == 1 and member[0].kind == "ref" for member in node.args()
        ):
            continue
        members = node.args()
        if len(members) > 1 and (
            any(parse_member_uname(member[0].text)[2] == "all" for member in members)
            or len(_mdx_extract_dimensions(
                node.text, dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )) > 1
        ):
            raise ValueError("A KPI member set must select members at the same hierarchy level.")

    audit = _assert_axis_member_references_applied if subselect_axis else _assert_where_members_applied
    audit(
        where_expr,
        where_filters,
        dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    # The All member restricts nothing, so it needs no filter: Excel writes it
    # for a report filter that is still on (All) (Bug-19605).
    restricting = where_expr
    for node in parsed_slicer.walk():
        if node.kind == "ref" and parse_member_uname(node.text)[2] == "all":
            restricting = restricting[:node.start] + " " * (node.end - node.start) + restricting[node.end:]
    extracted_dimensions = set(_mdx_extract_dimensions(
        restricting,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    ))
    untranslated_dimensions = sorted(
        dimension for dimension in extracted_dimensions
        if dimension not in where_filters
    )
    if untranslated_dimensions:
        raise ValueError(
            "KPI slicer dimensions "
            f"{', '.join(untranslated_dimensions)!r} have no supported "
            "filter equivalent; refusing to evaluate an unsliced KPI."
        )
    _reject_unrepresentable_kpi_range_unions(
        where_expr,
        where_filters,
        dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )


def _kpi_report_filters(
    statement: str,
    dimensions_meta: list[dict[str, Any]],
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Project the MDX report population onto the governed KPI filter API."""
    maps = {
        "hierarchy_level_dim_map": hierarchy_level_dim_map,
        "hierarchy_default_dim_map": hierarchy_default_dim_map,
    }
    parsed = _parse_mdx_for_execute(statement)
    selections = [(parsed.where_text, False)]
    subselect = parsed.subselect
    while subselect is not None:
        if any(axis.non_empty for axis in subselect.axes):
            raise ValueError("An MDX NON EMPTY subselect has no KPI filter equivalent.")
        selections.append((subselect.where_text, False))
        selections.extend((axis.raw_expr, True) for axis in subselect.axes)
        subselect = subselect.subselect

    for expression, is_axis in selections:
        if expression.strip():
            selection = _mdx_extract_where_filters(
                expression, dim_names, exclude_level_expansions=is_axis, **maps,
            )
            if any("not_any" in entry for entry in _correlated_filter_entries(selection)):
                continue  # Read completely; the translation below refuses it in plain words.
            _validate_kpi_slicer(expression, selection, dim_names, subselect_axis=is_axis, **maps)

    filters, _ = _mdx_report_filter_scope(
        statement, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
    )
    return _translate_kpi_slicer_filters(filters, dimensions_meta)


def _translate_kpi_slicer_filters(
    where_filters: dict[str, list[Any]],
    dimensions_meta: list[dict[str, Any]],
    *,
    member_coordinates: bool = False,
) -> list[dict[str, Any]]:
    """Encode the merged report population as model-service request filters."""
    if _CORRELATED_FILTER_KEY in where_filters:
        # The KPI evaluation request takes one condition per field, all of
        # which must hold. A selection that ties members across the levels of
        # a hierarchy needs an OR of per-member conditions, which that request
        # cannot carry.
        raise ValueError(
            "The filter on this KPI leaves members out, or it selects members "
            "under different parents, at different hierarchy levels, or as a "
            "range across parents. A KPI accepts one list of selected members "
            "per field: select the members you want at one level under one "
            "parent, or use the KPI's underlying measure, which supports this "
            "filter."
        )
    if not where_filters:
        return []

    dimension_ids: dict[str, str] = {}
    for dimension in dimensions_meta:
        if not isinstance(dimension, dict):
            continue
        dimension_id = dimension.get("id") or dimension.get("dimension_id")
        dimension_name = dimension.get("name") or dimension.get("display_name")
        if dimension_id is not None and dimension_name:
            dimension_ids[str(dimension_name).casefold()] = str(dimension_id)

    translated: list[dict[str, Any]] = []
    for dimension_name, values in where_filters.items():
        if not values:
            raise ValueError(
                f"KPI slicer dimension '{dimension_name}' has an empty member "
                "intersection; refusing to evaluate an unsliced KPI."
            )
        dimension_id = dimension_ids.get(str(dimension_name).casefold())
        if not dimension_id:
            raise ValueError(
                f"KPI slicer dimension '{dimension_name}' has no model filter "
                "equivalent; refusing to evaluate an unsliced KPI."
            )
        normal_values: list[Any] = []
        for value in values:
            if not member_coordinates and str(value).startswith(_RANGE_PREFIX):
                payload = str(value)[len(_RANGE_PREFIX):]
                try:
                    start, end = payload.split(_RANGE_SEP, 1)
                except ValueError as exc:
                    raise ValueError(
                        f"KPI slicer for '{dimension_name}' has an invalid "
                        "range and cannot be translated."
                    ) from exc
                translated.append({
                    "dimension_id": dimension_id,
                    "operator": "between",
                    "values": [
                        decode_member_key_token(start), decode_member_key_token(end),
                    ],
                })
            else:
                normal_values.append(value)
        if normal_values == [None]:
            translated.append({"dimension_id": dimension_id, "operator": "is_null"})
        elif any(value is None for value in normal_values):
            raise ValueError("A KPI member list cannot combine blank and non-blank members.")
        elif len(normal_values) == 1:
            translated.append({
                "dimension_id": dimension_id,
                "operator": "eq",
                "value": normal_values[0],
            })
        elif normal_values:
            translated.append({
                "dimension_id": dimension_id,
                "operator": "in",
                "values": normal_values,
            })
    if not translated:
        raise ValueError(
            "The KPI slicer has no supported filter equivalent; refusing to "
            "evaluate an unfiltered KPI."
        )
    return translated


def _fixed_kpi_status(kpi: dict[str, Any]) -> int | CellError | None:
    native = kpi_native(kpi)
    if native.status_kind == "literal":
        return native.status_value
    if native.status_kind == "unsupported":
        return CellError(
            "This custom KPI status cannot be calculated in Excel. "
            "Refresh the connection and select a KPI with a supported status in the PivotTable field list. "
            "A modeller can replace the custom status with KPI status bands."
        )
    return None


async def _maybe_resolve_kpi_members(
    *,
    statement: str,
    model_id: str,
    project_id: str,
    tenant_slug: str,
    jwt_token: str,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
    dim_names: set[str],
    model_slug: str,
    persona_id: str | None,
    is_technical_view: bool,
    session_vars: dict[str, str] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Resolve KPI member functions (KPIValue/KPIGoal/KPIStatus/KPITrend).

    Bug-9453: ``session_vars`` are the Execute's XMLA <Parameters>; every
    governed KPI evaluation below carries them.

    Returns columns, rows and measure metadata for a single-cell-per-function MDDataSet
    response, or ``None`` when the statement contains no KPI member function so
    the caller falls through to the normal SQL path (Bug-3657).

    All four properties come from the governed KPI evaluation. Excel's
    CUBEKPIMEMBER uses the WHERE slicer of a measureless ``SELECT FROM [cube]``.
    A dimension slicer alongside the KPI is honoured as a filter.
    """
    found = find_kpi_member_functions(statement)
    if not found:
        return None
    declared = {name.casefold() for name in _mdx_declared_calc_measures(statement)}
    plain = [
        name for name in _mdx_measure_refs_any_form(
            _mdx_axis_expr(statement, 0) + " " + _mdx_axis_expr(statement, 1)
        ) if name.casefold() not in declared
    ]
    if plain:
        # Only the KPI functions are evaluated here, so a measure beside them
        # would come back blank (Bug-17557).
        raise ValueError(
            f"Measure '{plain[0]}' and a KPI function such as {found[0][1]} cannot share an axis. "
            "Query the measure and the KPI functions in separate statements."
        )

    # The caller passed the router's persona-bound field surface, matching
    # Discover. KPI eligibility uses only those addressable measure members.
    kpis = await _load_model_kpis_cached(
        model_id=model_id, tenant_slug=tenant_slug, jwt_token=jwt_token,
        project_id=project_id, persona_id=persona_id, deployed_version_id=None,
    )
    kpis = filter_kpis_for_native_xmla(kpis, measures_meta)
    requested_kpi_ids: dict[str, str] = {}
    fixed_statuses: dict[str, tuple[str, int | CellError]] = {}
    for _, fn, name in found:
        kpi = resolve_kpi_member(kpis, name)
        kpi_id = str(kpi.get("id") or "")
        if not kpi_id:
            raise ValueError(f"KPI '{name}' has no id for governed evaluation.")
        if fn == "KPIStatus" and (fixed := _fixed_kpi_status(kpi)) is not None:
            fixed_statuses[name] = (kpi_id, fixed)
        else:
            requested_kpi_ids[name] = kpi_id

    kpi_slicer_filters = _kpi_report_filters(
        statement, dimensions_meta, dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )

    members: dict[str, tuple[str, str]] = {}
    row: dict[str, Any] = {}

    # Bug-6608 (un-gated 2026-07-21): every KPI member function resolves through
    # the SINGLE governed model-service ``/evaluate`` authority — the SAME pipeline
    # the SPA scorecard and the Excel custom function consume — so all surfaces
    # return one result. This fixes:
    #   * F-025-01 — KPIStatus now returns the governed −1/0/1 RAG verdict
    #     (``kpi_threshold.evaluate_threshold``), identical to the scorecard and the
    #     Excel custom function, instead of the raw value the Bug-6608 by-design
    #     decision served. The report-builder traffic-light iconSet (calibrated for
    #     the −1/0/1 domain, useExcel.ts ``kpiIconCriteria``) now colours correctly.
    #   * G-002-01 — composite / ratio value expressions and expression / prior-period
    #     goals resolve (the pipeline compiles the DSL), where the gateway's own
    #     single-measure ``_measure_cell`` resolution could not.
    # A per-KPI evaluation is cached within this call. Sliced members share one
    # batch request so KPIValue+KPIGoal+KPIStatus for one KPI receive the exact
    # same translated filter context.
    eval_cache: dict[str, dict[str, Any]] = {}
    batch_eval_cache: dict[str, dict[str, Any]] = {}

    async def _governed_eval(kpi_id: str, name: str) -> dict[str, Any]:
        cached = eval_cache.get(kpi_id)
        if cached is not None:
            return cached
        if kpi_slicer_filters:
            if not batch_eval_cache:
                batch_eval_cache.update(await evaluate_kpi_batch(
                    list(dict.fromkeys(requested_kpi_ids.values())),
                    model_id=model_id,
                    project_id=project_id,
                    tenant_slug=tenant_slug,
                    jwt_token=jwt_token,
                    filters=kpi_slicer_filters,
                    persona_id=persona_id,
                    session_vars=session_vars,
                ))
            result = batch_eval_cache.get(kpi_id)
            if result is None:
                raise ValueError(
                    f"KPI '{name}' was not returned by the governed batch "
                    "evaluation; refusing to substitute an unfiltered value."
                )
            eval_cache[kpi_id] = result
            return result
        result = await evaluate_kpi_governed(
            kpi_id=kpi_id,
            model_id=model_id,
            project_id=project_id,
            tenant_slug=tenant_slug,
            jwt_token=jwt_token,
            persona_id=persona_id,
            session_vars=session_vars,
        )
        eval_cache[kpi_id] = result
        return result

    for _, fn, name in found:
        col_name = kpi_function_column(fn, name)
        prop = fn[3:].lower()
        if prop == "status" and name in fixed_statuses:
            kpi_id, status = fixed_statuses[name]
            members[col_name] = (kpi_id, prop)
            row[col_name] = status
            continue
        kpi_id = requested_kpi_ids[name]
        ev = await _governed_eval(kpi_id, name)
        require_kpi_evaluation(ev, name)
        members[col_name] = (kpi_id, prop)
        row[col_name] = kpi_property_value(ev, prop)
    return list(members), [row], kpi_support_measures(kpis, members, measures_meta)


def _project_kpi_calculation_aliases(
    calculations: Sequence,
    columns: list[str],
    rows: list[dict[str, Any]],
    measures: list[dict[str, Any]],
) -> frozenset[str]:
    """Expose a direct KPI call under its query-scoped calculated member name."""
    declared = Counter(calc.name.casefold() for calc in calculations if not calc.dim_name)
    by_name = {measure["name"]: measure for measure in measures}
    evaluated = set()
    for calc in calculations:
        if calc.dim_name:
            continue
        call = kpi_member_call(parse_mdx_calc_expression(calc.expression))
        if call is None:
            continue
        source = kpi_function_column(*call)
        if declared[calc.name.casefold()] != 1 or (calc.name in by_name and calc.name != source):
            raise ValueError(f"Calculated KPI member '{calc.name}' has an ambiguous name.")
        if source not in by_name:
            raise ValueError(f"Calculated KPI member '{calc.name}' has no governed result.")
        if calc.name != source:
            columns.append(calc.name)
            for row in rows:
                row[calc.name] = row[source]
            measures.append({**by_name[source], "name": calc.name, "display_name": calc.name})
        evaluated.add(calc.name)
    return frozenset(evaluated)


def _build_trust_info_measures() -> list[dict[str, Any]]:
    """Phase 5 of the semantic-layer plan: synthetic info measures
    surfaced under the `Info` display folder of every cube.

    The values themselves are filled in lazily by the model-service trust
    metadata pipeline; here we only declare the measure names so they
    appear in the PivotTable Field List. When a user drops one onto a
    pivot, the executor returns a constant string for that measure.
    """
    folder = "Info"
    # Bug-9847: all three return STRING cells (a timestamp, a connection type
    # and a person), so they must advertise a string DATA_TYPE. Declaring the
    # type here keeps the declaration next to the values these measures serve;
    # `mdschema.measure_data_type` is the single consumer for both the
    # MDSCHEMA_MEASURES and the DBSCHEMA_COLUMNS rowsets. `xmla_data_type` is
    # the WIRE type of the cells, deliberately not the `data_type` a real
    # measure carries (that is its source column's type).
    presentations = (
        ("Last Refreshed", "Most recent aggregate refresh timestamp for this model."),
        ("Source System", "Underlying connection type powering this model."),
        ("Owner", "Modeller responsible for this model."),
        ("Data Refreshed", "Start time of the most recent scheduled aggregate refresh sweep that refreshed this model."),
    )
    return [
        {
            "name": internal,
            "display_name": display,
            "description": description,
            "display_folder": folder,
            "default_agg": "min",
            "xmla_data_type": "string",
            "is_hidden": False,
        }
        for internal, (display, description) in zip(_INFO_MEASURES, presentations)
    ]


# ---------------------------------------------------------------------------
# MDX → SQL translation
# ---------------------------------------------------------------------------

def _caption_dimension_names(
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_meta: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Bug-8285: the dimension names the router may caption (ExecuteRequest.caption_dimensions).

    Owner decision 2026-10-01 (Bug-10627): only a dimension that keys a
    hierarchy level with a declared display attribute is captioned, and the
    query-router owns that decision (from deployed ids). The gateway therefore
    offers every dimension name it can send, including virtual hierarchy-level
    names, and the consumer follows the companion columns the router returns
    (``mdx_execute.caption_companion_columns``). Returns the pre-alias SOURCE
    dimension names, matching the names the router binds against.
    """
    names, _levels, _defaults = _build_hierarchy_dimension_map(
        dimensions_meta or [], hierarchy_meta or [],
    )
    return sorted(n for n in names if n)


class _StatementUnanswerable(Exception):
    """The client's statement cannot be answered; the text is what it is told."""


def _reason_with_caption(
    reason: str, measures: list[str], captions: dict[str, str],
) -> str:
    """The router's *reason* for *measures*, preceded by their captions when a
    caption is not the name the reason already uses.

    The router names a measure as the model does; a PivotTable field list
    shows its caption.
    """
    shown = [
        captions.get(name.lower(), name) for name in measures
    ]
    shown = [
        caption for caption, name in zip(shown, measures)
        if caption and caption.casefold() != name.casefold()
    ]
    return f"{', '.join(shown)}: {reason}" if shown else reason


def _with_empty_measures(
    result: dict[str, Any], measures: list[str],
) -> dict[str, Any]:
    """*result* with an empty column for each of *measures* (Bug-10945).

    For measures the query-router reported as having no value at the grain
    asked for: they were asked for, so they are columns of the answer, and
    every cell is empty. A column the result already has is never touched.
    """
    if not measures:
        return result
    present = list(result.get("columns", []))
    missing = [m for m in measures if m not in present]
    empty = dict.fromkeys(missing)
    return {
        **result,
        "columns": present + missing,
        "rows": [{**empty, **row} for row in result.get("rows", [])],
    }


def _statement_to_sql(
    statement: str,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_meta: list[dict[str, Any]] | None = None,
    model_slug: str = "",
    subtotal_hierarchies: list | None = None,
    constant_measure_names: set[str] | None = None,
    calc_members: list[Any] | None = None,
    relative_context_mode: str | None = None,
    undefined_measures: frozenset[str] = frozenset(),
    empty_cell_measures: frozenset[str] = frozenset(),
    refuse_displayed_undefined: bool = False,
    calculation_coordinates: dict[str, list[Any]] | None = None,
    calculation_dimensions: list[str] | None = None,
    report_filters: tuple[dict[str, list[str]], dict[str, list[str]]] | None = None,
) -> tuple[str, str]:
    text = _strip_leading_mdx_comments((statement or "").strip())
    return _mdx_to_sql(
        text,
        measures_meta,
        dimensions_meta,
        hierarchy_meta=hierarchy_meta,
        model_slug=model_slug,
        subtotal_hierarchies=subtotal_hierarchies,
        constant_measure_names=constant_measure_names,
        calc_members=calc_members,
        relative_context_mode=relative_context_mode,
        calculation_coordinates=calculation_coordinates, calculation_dimensions=calculation_dimensions,
        undefined_measures=undefined_measures,
        empty_cell_measures=empty_cell_measures,
        refuse_displayed_undefined=refuse_displayed_undefined,
        report_filters=report_filters,
    )


def _subtotal_budget_fault(exc: RollupGrainBudgetExceeded) -> Response:
    logger.warning("Execute refused: %s", exc)
    return _soap_fault(
        f"This PivotTable layout needs {exc.planned} subtotal queries across "
        f"{exc.hierarchies} fields, above the configured limit of {exc.budget}. "
        "Remove fields from the axis, or turn off subtotals for some of them, and refresh.",
        "Server",
    )


def _subtotal_grain_budget() -> int:
    """Configured hard cap on rollup grain queries per Execute (review F4)."""
    try:
        val = int(system_snapshot_get("gateway.subtotal_grain_max_queries"))
        return val if val > 0 else 64
    except (TypeError, ValueError):
        return 64


def _prepare_session_cube_query(view, dimensions, hierarchies, model_slug):
    """Bind private coordinates; reuse the ordinary typed member predicate."""
    import sqlglot
    from sqlglot import exp
    from src.dax.session_cube_query import SessionCubeQuery
    projected_fields = [d for d in view.dimensions if d.get("source") != "hierarchy"]
    projected_hierarchies = [d for d in view.dimensions if d.get("source") == "hierarchy"]
    planner_hierarchies = _mdx_hierarchies_for_flat_references(
        projected_fields, projected_fields, projected_hierarchies, projected_hierarchies,
    )
    planner_view = replace(view, dimensions=projected_fields + planner_hierarchies)

    source_types = _dim_type_map_from_meta(dimensions)

    def member_predicate(paths):
        if paths and all(len(path) == 1 and path[0][0] == paths[0][0][0] for path in paths):
            name = paths[0][0][0]
            col = exp.column(name, quoted=True)
            values = [
                sqlglot.parse_one(_where_literal(value, source_types.get(name)), read="postgres")
                for ((_, value),) in paths if value is not None
            ]
            clauses = []
            if len(values) == 1:
                clauses.append(exp.EQ(this=col.copy(), expression=values[0]))
            elif values:
                clauses.append(exp.In(this=col.copy(), expressions=values))
            if any(value is None for ((_, value),) in paths):
                clauses.append(exp.Is(this=col.copy(), expression=exp.Null()))
            if clauses:
                return exp.or_(*clauses).sql(dialect="postgres")
        alternatives = []
        for path in paths:
            terms = [
                exp.Is(this=exp.column(name, quoted=True), expression=exp.Null())
                if value is None else sqlglot.parse_one(
                    f'{_qi("postgres", name)} = {_where_literal(value, source_types.get(name))}',
                    read="postgres",
                ) for name, value in path
            ]
            alternatives.append(exp.and_(*terms))
        return exp.or_(*alternatives).sql(dialect="postgres")

    return SessionCubeQuery(
        planner_view, dimensions, hierarchies, model_slug=model_slug,
        query_budget=_subtotal_grain_budget(), member_limit=_member_page_limit(),
        member_predicate=member_predicate,
        other_caption=str(system_snapshot_get("gateway.xmla_grouping_other_caption")),
    )


def _subtotal_grain_concurrency() -> int:
    """Configured cap on concurrent subtotal/re-query SQL fan-out (F-002-16)."""
    try:
        val = int(system_snapshot_get("gateway.subtotal_grain_max_concurrency"))
        return val if val > 0 else 4
    except (TypeError, ValueError):
        return 4


async def _gather_bounded(coro_factories: list, limit: int) -> list:
    """Run *coro_factories* (zero-arg callables returning coroutines) with at
    most *limit* in flight at once.

    F-002-16: a deep multi-hierarchy pivot fans out the cross-product of grain
    levels (e.g. two 4-level hierarchies → up to 24 grain queries) plus
    per-partition re-queries, each hitting the query-router and source DB. A
    bare ``asyncio.gather`` fired them all at once; this caps concurrency with a
    semaphore so one pivot cannot saturate the downstream.
    """
    import asyncio

    sem = asyncio.Semaphore(max(1, limit))

    async def _run(factory):
        async with sem:
            return await factory()

    return await asyncio.gather(*[_run(f) for f in coro_factories])


# Bug-5558: plain integer/decimal literal regex matching the Bug-5538 pattern
# in query-router conditions.py. Tight: no exponent, no leading ``+``, no
# surrounding whitespace, ASCII digits only.


def _dim_type_map_from_meta(
    dimensions_meta: list[dict[str, Any]],
) -> dict[str, str]:
    """Build a {dim_name: data_type} map from dimension metadata.

    Used by ``_build_where_sql_clauses`` to render type-aware WHERE literals
    (Bug-5558). Missing or None data_type entries are omitted so callers
    get an empty dict when no type info is available.
    """
    result: dict[str, str] = {}
    for d in dimensions_meta:
        name = d.get("name")
        dt = d.get("data_type")
        if name and dt:
            result[name] = dt
    return result








def _mdx_report_filter_scope(
    mdx: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict,
    hierarchy_default_dim_map: dict,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """The statement's slicer and subcube population, shared by its queries."""
    filters = _mdx_extract_where_filters(
        _mdx_where_expr(mdx), dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    subselect = _mdx_extract_subselect_filters(
        mdx, dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    _merge_mdx_member_filter_scope(filters, subselect, context="WHERE/subselect filters")
    return filters, subselect


def _build_where_sql_clauses(
    where_filters: dict[str, list[Any]],
    quote_fn: Callable[[str], str],
    dim_type_map: dict[str, str] | None = None,
) -> list[str]:
    """Convert MDX-extracted where_filters into SQL WHERE clause parts.

    Bug-5558: when *dim_type_map* is provided, numeric dimension values are
    rendered as bare numeric literals (no single-quote wrapping) so BigQuery
    INT64/FLOAT64 columns receive the correct type instead of a STRING
    literal that triggers a type-mismatch error. Non-numeric or
    non-validating values always fall back to quoted string literals.
    """
    dim_types = dim_type_map or {}

    clauses: list[str] = []
    for dim, vals in where_filters.items():
        if not dim:
            continue
        if dim == _CORRELATED_FILTER_KEY:
            for entry in _correlated_filter_entries(where_filters):
                clauses.append(
                    _correlated_filter_sql(entry, quote_fn, dim_types)
                )
            continue
        if not vals:
            # An explicit same-grain intersection can be empty. Preserve that
            # restriction as an empty result instead of omitting the predicate.
            clauses.append("1 = 0")
            continue
        qd = quote_fn(dim)
        col_type = dim_types.get(dim)
        between_vals = [v for v in vals if isinstance(v, str) and v.startswith(_RANGE_PREFIX)]
        normal_vals = [v for v in vals if v is None or not (isinstance(v, str) and v.startswith(_RANGE_PREFIX))]
        for bv in between_vals:
            payload = bv[len(_RANGE_PREFIX):]
            start_key, end_key = payload.split(_RANGE_SEP, 1)
            start_lit = _where_literal(decode_member_key_token(start_key), col_type)
            end_lit = _where_literal(decode_member_key_token(end_key), col_type)
            clauses.append(f"{qd} BETWEEN {start_lit} AND {end_lit}")
        if normal_vals:
            has_null = any(v is None for v in normal_vals)
            typed_vals = [v for v in normal_vals if v is not None]
            if len(typed_vals) == 1:
                lit = _where_literal(typed_vals[0], col_type)
                value_clause = f"{qd} = {lit}"
            elif typed_vals:
                in_list = ", ".join(_where_literal(v, col_type) for v in typed_vals)
                value_clause = f"{qd} IN ({in_list})"
            else:
                value_clause = ""
            if has_null and value_clause:
                clauses.append(f"({qd} IS NULL OR {value_clause})")
            elif has_null:
                clauses.append(f"{qd} IS NULL")
            elif value_clause:
                clauses.append(value_clause)
    return clauses


def _topn_member_predicate(
    *,
    detail_rows: list[dict[str, Any]],
    grain_dim_cols: list[str],
    quote_fn: Callable[[str], str],
    dim_type_map: dict[str, str] | None = None,
    decode_jsonb_driver_text: bool = False,
) -> str | None:
    """Build a WHERE predicate constraining grain queries to the Top-N member set.

    F-002-01: a Top-N (TopCount/BottomCount) pivot applies ``ORDER BY <measure>
    ... LIMIT N`` to the DETAIL query only. The subtotal / grand-total grain
    queries are built independently from ``where_sql`` and never receive the
    ranked member set, so they aggregate ALL members (e.g. 6 rows) beneath a
    detail axis that shows only the surviving N (e.g. 5 rows) — a silently wrong
    subtotal / grand total.

    The detail result has already had the Top-N ``LIMIT`` applied, so its rows
    are exactly the surviving members. Every coarser subtotal is by definition
    the aggregate over those same surviving detail children, so constraining each
    grain query to the exact set of surviving detail-grain dimension tuples makes
    every requested grain agree with the visible members. Returns the SQL
    predicate (a single-column ``IN`` list, or an ``OR`` of composite tuple
    equalities for a multi-column grain), or ``None`` when there is nothing to
    constrain (no rows, or no grain dimension columns).
    """
    if not detail_rows or not grain_dim_cols:
        return None

    dim_types = dim_type_map or {}

    # Distinct surviving member tuples over the detail grain, preserving first
    # appearance order for deterministic SQL (and stable test assertions).
    seen: set[tuple] = set()
    tuples: list[tuple] = []
    if decode_jsonb_driver_text:
        from shared.typed_member_ref import decode_jsonb_source_value

    for row in detail_rows:
        key = tuple(
            decode_jsonb_source_value(row.get(c))
            if decode_jsonb_driver_text
            and str(dim_types.get(c, "")).strip().casefold() == "jsonb"
            else row.get(c)
            for c in grain_dim_cols
        )
        identity = tuple(member_key_identity(value) for value in key)
        if identity in seen:
            continue
        seen.add(identity)
        tuples.append(key)

    if not tuples:
        return None

    def _lit(col: str, value: Any) -> str:
        col_type = dim_types.get(col)
        if value is None:
            # A NULL member value cannot participate in an equality/IN predicate;
            # match it explicitly so a surviving NULL-keyed member is not dropped
            # from the constrained subtotal (which would re-introduce the wrong
            # total this fix exists to prevent).
            return None
        return _where_literal(value, col_type)

    # Single-column grain: a compact IN (...) list, with an explicit NULL branch
    # when a surviving member key is NULL.
    if len(grain_dim_cols) == 1:
        col = grain_dim_cols[0]
        qc = quote_fn(col)
        has_null = any(t[0] is None for t in tuples)
        in_lits = [_lit(col, t[0]) for t in tuples if t[0] is not None]
        parts: list[str] = []
        if in_lits:
            parts.append(f"{qc} IN ({', '.join(in_lits)})")
        if has_null:
            parts.append(f"{qc} IS NULL")
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"

    # Multi-column grain: OR of composite tuple equalities. Each surviving tuple
    # becomes ``(col_a = v_a AND col_b = v_b ...)`` so the constraint matches the
    # exact member combinations that survived Top-N, not the cross-product.
    tuple_clauses: list[str] = []
    for t in tuples:
        conds: list[str] = []
        for col, value in zip(grain_dim_cols, t):
            qc = quote_fn(col)
            if value is None:
                conds.append(f"{qc} IS NULL")
            else:
                conds.append(f"{qc} = {_lit(col, value)}")
        tuple_clauses.append("(" + " AND ".join(conds) + ")")
    if not tuple_clauses:
        return None
    return "(" + " OR ".join(tuple_clauses) + ")"


def _topn_requery_survivor_predicate(
    *,
    rows: list[dict[str, Any]],
    columns: list[str],
    dim_names_set: set[str],
    axis_aliases: dict[str, str],
    dimensions_meta: list[dict[str, Any]],
) -> tuple[str | None, list[str]]:
    """Derive the Top-N survivor WHERE predicate for a calc-member re-query.

    Bug-8283: on a Top-N (TopCount/BottomCount) pivot the calc-member
    ("Show Values As") denominator / aggregate re-queries must aggregate ONLY
    the surviving ranked members. This is the PURE derivation used by
    ``_handle_execute`` — extracted so its correctness on merged / aliased
    inputs can be pinned by a revert-guarding unit test.

    Returns ``(predicate, grain_cols)`` where ``predicate`` is the SQL member-set
    constraint (or ``None`` if it cannot be built) and ``grain_cols`` is the
    post-alias grain column list (used by the caller's fail-loud guard: a
    non-empty ``grain_cols`` with a ``None`` predicate must SOAP-fault rather
    than emit an all-member denominator).

    Three properties this function guarantees, each guarding a distinct
    silent-wrong / hard-fail failure the review rounds found:

    1. DETAIL rows only (R3 finding 1). When the pivot also has a subtotal
       hierarchy, ``rows`` is the MERGED result — subtotal / grand-total rows
       (tagged ``SUBTOTAL_LEVEL_KEY != "detail"``) have ``None`` in their finer
       dimension columns and would inject spurious ``... IS NULL`` survivor
       branches matching hidden blank-member fact rows = contaminated
       denominator. Filter to detail rows, exactly as the evaluator does
       (``mdx_calc_members.py``). A flat pivot has no subtotal rows (no-op).
    2. POST-alias grain cols (R1 finding 1). This runs AFTER
       ``_alias_result_dimensions_for_hierarchy_axes`` renamed result columns to
       hierarchy-alias names, so grain cols are keyed on ``dim_names_set`` (built
       from post-alias ``dimensions_meta``), matching the post-alias ``columns``
       and the re-query specs' ``_dim_cols`` basis. Keying on the pre-alias set
       would find no grain cols -> None -> unconstrained denominator.
    3. SOURCE identifiers in the SQL (R4 finding 1). The re-query is bound by the
       query-router as canonical postgres, whose binder resolves SOURCE
       dimension / level names, not bare MDX hierarchy-alias names. Translate
       each grain col back to its source name via ``axis_aliases``
       (alias->source) for BOTH the quoted identifier and the row-value lookup
       (aliased detail rows retain both keys); this also lets the ``dim_type_map``
       recover the source dim's ``data_type`` (the appended alias meta entry has
       none), so a numeric member renders as a bare literal not a string.
    """
    from src.dax.subtotal_engine import select_detail_rows

    detail_rows = select_detail_rows(rows)
    # Grain cols are alias names post-rename; find them via the post-alias set.
    grain_cols = [c for c in columns if c in dim_names_set]
    # Translate to source names for the SQL (bindable identifiers + source row
    # key + source data_type). Non-aliased cols map to themselves.
    source_cols = [axis_aliases.get(c, c) for c in grain_cols]
    predicate = _topn_member_predicate(
        detail_rows=detail_rows,
        grain_dim_cols=source_cols,
        quote_fn=lambda n: _qi("postgresql", n),
        dim_type_map=_dim_type_map_from_meta(dimensions_meta),
        decode_jsonb_driver_text=True,
    )
    return predicate, grain_cols


def _translate_requery_partition_identifiers(
    *,
    agg_specs: list,
    denom_specs: list,
    axis_aliases: dict[str, str],
) -> None:
    """Bug-8327: translate calc-member re-query partition-pin identifiers
    alias->source in place.

    The re-query partition pins (``ReQuerySpec.dim_col`` / ``partition_dims`` and
    ``DenomReQuerySpec.partition_dims``) are built by the planners from the
    POST-alias axis column names (``_dim_cols``, keyed on the post-alias
    ``dim_names_set``). But every calc-member re-query is executed through the
    query-router as canonical postgres, whose binder resolves SOURCE dimension /
    level names — not MDX hierarchy-alias names. On an ALIASED pivot the
    untranslated alias identifiers therefore fail to bind and FAULT the whole
    Execute re-query.

    Bug-8283 already fixed the Top-N SURVIVOR predicate this way (see
    ``_topn_requery_survivor_predicate`` — post-alias keying + alias->source
    identifier translation). The partition-pin path was left untranslated; this
    applies the SAME translation to it. Only the emitted IDENTIFIERS are rewritten
    — the partition VALUES were already read from the post-alias detail rows and
    are correct as-is. Non-aliased columns map to themselves, so this is a no-op
    on a flat (unaliased) pivot, which is what makes it revert-guardable by an
    aliased-pivot unit test.
    """
    if not axis_aliases:
        return
    for sp in agg_specs or []:
        sp.dim_col = axis_aliases.get(sp.dim_col, sp.dim_col)
    for sp in [*(agg_specs or []), *(denom_specs or [])]:
        sp.partition_dims = [axis_aliases.get(d, d) for d in sp.partition_dims]
        sp.partition_member_sets = {
            axis_aliases.get(d, d): values for d, values in sp.partition_member_sets.items()
        }
        translated: dict[str, set[str]] = {}
        for dim, sources in sp.blank_sources.items():
            translated.setdefault(axis_aliases.get(dim, dim), set()).update(sources)
        sp.blank_sources = {
            dim: frozenset(sources) for dim, sources in translated.items()
        }
        sp.dim_types = {
            axis_aliases.get(dim, dim): data_type
            for dim, data_type in sp.dim_types.items()
        }


class _TopNSpec:
    __slots__ = ("count", "measure", "descending", "filter_span", "call_span")

    def __init__(
        self, count: int, measure: str, descending: bool,
        filter_span: tuple[int, int] | None = None,
    ) -> None:
        self.count = count
        self.measure = measure
        self.descending = descending
        # Bug-11508: the span of a ``Filter()`` call that is the ranked set
        # (``TopCount(Filter(<set>, <cond>), N, m)``). The filter must be
        # translated by a filter channel, which then applies before the LIMIT.
        self.filter_span = filter_span
        # Bug-11515: the span of the TopCount/BottomCount call itself.
        self.call_span: tuple[int, int] | None = None


class _FilterCond:
    __slots__ = ("measure", "operator", "value", "coalesce_default")

    def __init__(
        self,
        measure: str,
        operator: str,
        value: str,
        coalesce_default: str | None = None,
    ) -> None:
        self.measure = measure
        self.operator = operator
        self.value = value
        # Bug-5523: when the MDX operand was `CoalesceEmpty([Measures].[m], d)`,
        # `coalesce_default` carries `d` so the HAVING can render
        # `COALESCE(AGG(m), d) op value` and reproduce MDX's treatment of empty/
        # null measure cells (which evaluate against `d`, not as unknown).
        self.coalesce_default = coalesce_default


class _FilterSpec:
    """A value filter over one or more measure-threshold predicates.

    The named-list compiler (`shared.named_list_compiler._compile_filter`) joins
    every condition with a single AND/OR inside one MDX `Filter(...)` call, e.g.
    ``Filter([cat].Members, [Measures].[a] > 1 AND [Measures].[b] < 2)``. The
    gateway must translate *all* predicates and the joining logic — dropping any
    of them would silently contradict the deployed named set and the model-
    service preview (`_build_filter_having`), which renders every condition.
    """

    __slots__ = ("conditions", "logic", "call_span")

    def __init__(self, conditions: list[_FilterCond], logic: str) -> None:
        self.conditions = conditions
        self.logic = logic
        # Bug-8960: the span of the Filter() call this spec consumed.
        self.call_span: tuple[int, int] | None = None


def _extract_topn_spec(axis_text: str, *, independent: bool = False) -> _TopNSpec | None:
    """Extract TopCount or BottomCount from MDX axis text.

    Bug-8721 (L18): read from the parsed axis expression. The first
    TopCount/BottomCount call (in text order) is the spec only when it has
    exactly three arguments: a single-element set, a whole-number count, and one
    bare ``[Measures].[m]`` ordering reference. Any other shape is not consumed,
    and the caller's call count then refuses the statement.
    """
    expr = parse_mdx_expression(axis_text)
    if expr.has_error:
        return None
    for node in expr.walk():
        if node.kind == "call" and node.name.lower() in ("topcount", "bottomcount"):
            spec = _topn_spec_from_call(node, independent=independent)
            if spec is not None:
                spec.call_span = (node.start, node.end)
                return spec
    return None


def _rank_domain_operand(node: MdxNode) -> MdxNode:
    while True:
        if node.kind in {"group", "set"} and len(node.items) == 1:
            node = node.items[0]
        elif (operand := membership_preserving_set_operand(node)) is not None:
            node = operand
        else:
            return node


def _topn_spec_from_call(call: MdxNode, *, independent: bool) -> _TopNSpec | None:
    args = call.args()
    # This translator consumes one complete set, a literal count, and one bare
    # measure ordering expression. Extra arguments or a computed order cannot
    # be discarded without changing the requested ranking.
    if len(args) != 3:
        return None
    first, count, order = args[0], args[1], args[2]
    # The set argument is one element: a comma anywhere inside it (a CrossJoin,
    # an enumerated set) is a composite argument this translator does not handle.
    # Bug-11508: one exception, a ``Filter()`` over such a set. Its condition is
    # translated by the filter channels (HAVING or WHERE), which SQL applies
    # before ORDER BY ... LIMIT: the ranking is over the filtered set.
    filter_span = None
    # Independent ranking uses Execute for the authored set, so an ordering
    # wrapper's option separator does not make its member domain composite.
    ranked = (_rank_domain_operand(first[0]),) if independent and len(first) == 1 else first
    if len(ranked) == 1 and ranked[0].kind == "call" and ranked[0].name.lower() == "filter":
        filter_call = ranked[0]
        filter_args = filter_call.args()
        if len(filter_args) != 2:
            return None
        filter_span = (filter_call.start, filter_call.end)
        ranked = filter_args[0]
        if independent and len(ranked) == 1:
            ranked = (_rank_domain_operand(ranked[0]),)
    if not ranked or any(n.kind == "comma" for item in ranked for n in item.walk()):
        return None
    if len(count) != 1 or count[0].kind != "number" or not count[0].text.isdigit():
        return None
    measure = _bare_measure_name(order[0]) if len(order) == 1 else None
    if measure is None:
        return None
    return _TopNSpec(
        count=int(count[0].text),
        measure=measure.strip(),
        descending=(call.name.lower() == "topcount"),
        filter_span=filter_span,
    )


def _topn_has_breakdown(
    spec: _TopNSpec, axes: str, detail_dims: list[str], dimension_map: dict,
) -> bool:
    # Both calls hold their input set in the first argument. For
    # TopCount(Filter(...)), use Filter's set, excluding its condition.
    start, end = spec.filter_span or spec.call_span
    source = axes[start:end]
    ranked = parse_mdx_expression(source).nodes[0].args()[0]
    ranked_dims = _mdx_extract_dimensions(source[ranked[0].start:ranked[-1].end], **dimension_map)
    breakdown = set(detail_dims).difference(ranked_dims)
    if breakdown and not ranked_dims:
        raise ValueError("TopCount/BottomCount with a breakdown requires a known member set.")
    return bool(breakdown)


async def _complete_rank_candidate_rows(
    statement, axis, detail, dimensions, hierarchies, rollups, calculations, measures, read_domain,
):
    """Attach empty measure inputs to governed members before ranking."""
    from src.dax.mdx_execute import (
        _extract_all_member_filters,
        _flat_axis_level_identity,
        _hierarchy_level_dims,
    )

    axis_expr = _mdx_axis_expr(statement, axis)
    parsed = parse_mdx_expression(axis_expr)
    refusal = "TopCount/BottomCount requires a complete member set at one declared level."
    candidate_values = detail.get("rows")
    if (parsed.has_error or len(parsed.nodes) != 1
            or detail.get("truncated") is not False or not isinstance(candidate_values, list)):
        raise ValueError(refusal)
    names, levels, defaults = _build_hierarchy_dimension_map(dimensions, hierarchies)
    # Keep the authored expression for Execute to render in its own order.
    node = _rank_domain_operand(parsed.nodes[0])
    label_predicates = []
    if node.kind == "call" and node.name.casefold() == "filter":
        label_predicates = _translate_label_filter_calls(
            node.text, names, levels, defaults, lambda name: _qi("postgresql", name),
        )
        if not label_predicates:
            predicate = _extract_filter_spec(node.text, {m["name"] for m in measures if m.get("name")})
            # A governed HAVING condition that rejects empty values defines its
            # complete membership in the sliced detail result.
            if predicate is not None and all(cond.coalesce_default is None for cond in predicate.conditions):
                return detail
            raise ValueError(refusal)
        operand = node.args()[0]
        if len(operand) != 1:
            raise ValueError(refusal)
        node = _rank_domain_operand(operand[0])

    if node.kind != "ref" or not _name_chain(node.segments, 0, 2):
        raise ValueError(refusal)
    namespace, hierarchy = (seg.text for seg in node.segments[:2])
    hier = _mdx_hierarchy_head(namespace, hierarchy)
    last = node.segments[-1]
    expanded = last.kind == "ident" and last.text.casefold() in {"members", "allmembers"}
    if not expanded and parse_member_uname(node.text)[2] not in {"key", "caption"}:
        raise ValueError(refusal)
    dimension_map = dict(dim_names=names, hierarchy_level_dim_map=levels, hierarchy_default_dim_map=defaults)
    dims = _mdx_extract_dimensions(node.text, **dimension_map)
    if len(dims) != 1 or any(not rollup.leaf_only for rollup in rollups):
        raise ValueError(refusal)
    dimension = dims[0]
    level, _, multi, _ = _flat_axis_level_identity(
        hier, dimension, _extract_all_member_filters(axis_expr).get(hier),
        dimensions, hierarchies, axis_expression=axis_expr,
    )
    key_dims = _hierarchy_level_dims(hier, level, dimensions, hierarchies) if multi else [dimension]
    columns = detail.get("columns") or []
    if not key_dims or not set(key_dims).issubset(columns):
        raise ValueError(refusal)
    hierarchy_dims = set(key_dims) | set(levels.get(hierarchy.casefold(), {}).values())
    filters = _member_domain_filters(_mdx_extract_subselect_filters(statement, **dimension_map), hierarchy_dims)
    _merge_mdx_member_filter_scope(
        filters, _mdx_extract_axis_member_filters(axis_expr, **dimension_map), context="ranked member domain",
    )
    domain = await read_domain(
        key_dims, filters, detail, caption_dimension=dimension,
        extra_predicates=[label.sql_clause for label in label_predicates],
    )

    def key(row):
        return tuple(member_key_identity(row[dim]) for dim in key_dims)

    if any(not isinstance(row, dict) or any(dim not in row for dim in key_dims) for row in candidate_values):
        raise ValueError(refusal)
    detail_rows = {key(row): row for row in candidate_values}
    domain_keys = {key(row) for row in domain["rows"]}
    if len(detail_rows) != len(candidate_values) or not detail_rows.keys() <= domain_keys:
        raise ValueError(refusal)
    if domain_keys == detail_rows.keys():
        return detail
    if any(calc.calc_type not in {"arithmetic", "custom"} for calc in calculations):
        raise ValueError("TopCount/BottomCount could not evaluate its calculation at members without fact rows.")

    caption = (detail.get("caption_columns") or {}).get(dimension)
    domain_caption = (domain.get("caption_columns") or {}).get(dimension)
    empty = dict.fromkeys(columns)
    rows = []
    for member in domain["rows"]:
        row = detail_rows.get(key(member))
        if row is None:
            row = {**empty, **{dim: member[dim] for dim in key_dims}}
            if caption and domain_caption:
                row[caption] = member.get(domain_caption)
        rows.append(row)
    return {**detail, "rows": rows}


async def _resolve_topn_breakdown(
    statement: str,
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
    evaluate: SetEvaluator,
    values_of: ValuesOf,
    presence_of: ValuesOf,
) -> tuple[str, dict[str, int] | None, tuple[int, set[tuple[str, ...]]] | None]:
    """Write a Top/BottomCount beside a breakdown as its governed member set."""
    from src.dax.mdx_calc_members import parse_calc_members
    from src.dax.subtotal_engine import strip_all_level_sets

    parsed = parse_mdx_statement(statement)
    if parsed.has_error or parsed.is_drillthrough:
        return statement, None, None
    from_start = parsed.from_clause_span[0]
    roots = [node for node in statement_axis_nodes(statement) or () if node.end <= from_start]
    calls = [
        (root, node) for root in roots for node in root.walk()
        if node.kind == "call" and node.name.casefold() in {"topcount", "bottomcount"}
    ]
    if len(calls) != 1:
        return statement, None, None  # The translator owns refusal of unsupported calls.
    root, call = calls[0]
    ancestors = [node for node in root.walk() if node.start < call.start < node.end]
    # Reduce the ordered member-set prefix before a CrossJoin adds coordinates
    # or Hierarchize asks the axis renderer to order the hierarchy.
    wrappers: set[str] = set()
    ranked_wrappers: list[tuple[MdxNode, MdxNode]] = []
    outer_non_empty: tuple[MdxNode, MdxNode] | None = None
    replacement_span = operand = call
    for parent in reversed(ancestors):
        name = parent.name.casefold()
        if parent.kind in {"set", "group"} and parent.items == (operand,):
            operand = parent
            continue
        if parent.kind != "call" or outer_non_empty is not None:
            return statement, None, None
        arguments = parent.args()
        if name == "crossjoin" and len(arguments) == 2 and (operand,) in arguments:
            wrappers.add(name)
        elif name == "hierarchize" and arguments and arguments[0] == (operand,):
            wrappers.add(name)
        elif (
            name in {"head", "tail", "subset"}
            and "crossjoin" not in wrappers
            and arguments and arguments[0] == (operand,)
        ):
            # The set-position reducer consumes the ordered literal set.
            if not wrappers:
                ranked_wrappers.append((parent, operand))
            else:
                wrappers.add(name)
        elif name in {"distinct", "addcalculatedmembers"} and arguments == [(operand,)]:
            if not wrappers:
                ranked_wrappers.append((parent, operand))
            elif name != "distinct":
                return statement, None, None
        elif (
            name in {"nonempty", "filter"} and not wrappers
            and len(arguments) == 2 and arguments[0] == (operand,)
        ):
            ranked_wrappers.append((parent, operand))
        elif (
            name == "nonempty" and "crossjoin" in wrappers and wrappers <= {"crossjoin", "hierarchize"}
            and len(arguments) == 2 and arguments[0] == (operand,)
        ):
            outer_non_empty = (parent, operand)
        else:
            return statement, None, None  # A parent may change the rank's evaluation context.
        operand = parent

    normalized = _normalize_wire_mdx(statement, dimensions_meta, hierarchy_defs)
    axes = " ".join(strip_all_level_sets(_mdx_axis_expr(normalized, axis)) for axis in (0, 1))
    spec = _extract_topn_spec(axes, independent=True)
    if spec is None:
        return statement, None, None
    names, levels, defaults = _build_hierarchy_dimension_map(dimensions_meta, hierarchy_defs)
    dimension_map = dict(dim_names=names, hierarchy_level_dim_map=levels, hierarchy_default_dim_map=defaults)
    detail_dims = _mdx_extract_dimensions(axes, **dimension_map)
    if not _topn_has_breakdown(spec, axes, detail_dims, dimension_map):
        return statement, None, None
    declared = {
        name.casefold(): member for member in parsed.with_members
        if (name := _mdx_measure_member_name(member.name))
    }
    operand_nodes = call.args()[0]
    rank_set = statement[operand_nodes[0].start:operand_nodes[-1].end]
    context_measures = []
    calculated_hierarchies = set()
    if parsed.with_members:
        if any(name.casefold() in declared for name in _mdx_measure_refs_any_form(rank_set)):
            raise ValueError("TopCount/BottomCount cannot evaluate a calculated measure in its input set.")
        from_where = _set_eval_from_clause(statement)
        context_measures = [
            name for reference in statement_references(f"SELECT {{}} ON 0 {from_where}")
            for name in _mdx_measure_refs_any_form(reference.node.text)
            if name.casefold() in declared
        ]
        dimension_declarations = [
            member.name for member in parse_mdx_statement(normalized).with_members
            if not _mdx_measure_member_name(member.name)
        ]
        if dimension_declarations:
            context = _normalize_wire_mdx(
                f"SELECT {rank_set} ON 0 {from_where}",
                dimensions_meta, hierarchy_defs,
            )
            dimension_members = {member_identity(name) for name in dimension_declarations}
            calculated_hierarchies = {parse_member_uname(name)[0].casefold() for name in dimension_declarations}
            for reference in statement_references(context):
                ref = reference.node
                if ref.kind != "ref":
                    continue
                adds_calculated_members = (
                    _name_chain(ref.segments, 0, 2)
                    and ref.segments[-1].kind == "ident"
                    and ref.segments[-1].text.casefold() == "allmembers"
                    and _mdx_hierarchy_head(ref.segments[0].text, ref.segments[1].text).casefold()
                    in calculated_hierarchies
                )
                if (
                    adds_calculated_members
                    or member_identity(ref.text) in dimension_members
                    or any(isinstance(k, CalculatedGroupKey) for k in parse_member_uname(ref.text)[3])
                ):
                    raise ValueError(
                        "TopCount/BottomCount cannot evaluate a calculated dimension member in its set or slicer."
                    )

    def measure_context(measures: list[str], *, ranking: bool = False, over_crossjoin: bool = False) -> str:
        from src.dax.mdx_calc_members import calculation_measure_dependencies

        _, reachable = calculation_measure_dependencies(
            {name: member.expression for name, member in declared.items()},
            [*measures, *context_measures],
        )
        dependencies = [declared[name] for name in reachable]
        if any(
            calc.calc_type in {"pct_row_total", "pct_col_total", "pct_axis_total"}
            or any(
                node.kind == "call" and node.name.casefold() == "axis"
                for expression in embedded_expressions(calc.expression)
                for node in expression.walk()
            )
            for calc in parse_calc_members(dependencies)
        ):
            raise ValueError("TopCount/BottomCount cannot use a calculation that depends on the report axes.")
        if over_crossjoin:
            for member in dependencies:
                expression = parse_mdx_calc_expression(member.expression)
                if expression is None or _bare_measure_name(expression) is None:
                    # The auxiliary query reads cells backed by result rows.
                    # A non-alias calculation can supply values at coordinates
                    # that have no fact row and are absent from that read.
                    raise ValueError(
                        "NonEmpty over a ranked CrossJoin cannot establish calculated measure "
                        "presence at coordinates without fact rows."
                    )
        # Display-only definitions can depend on axes that this auxiliary
        # request does not have. Project only its reachable measure definitions.
        unused = [member.name for name, member in declared.items() if name not in reachable]
        if ranking and not dependencies:
            # A model measure and its slicer do not use any of the report's
            # dimension calculations. They have already been checked above.
            unused.extend(member.name for member in parsed.with_members if not _mdx_measure_member_name(member.name))
        return drop_member_declarations(statement, unused)

    async def non_empty_members(
        parent: MdxNode, set_expr: str, *, empty: bool = False, over_crossjoin: bool = False,
    ) -> set[str]:
        context = parent.args()[1]
        if len(context) != 1:
            raise ValueError("NonEmpty over a ranked set requires an explicit set of measures.")
        measure_set = context[0]
        measure_args = [context]
        if measure_set.kind == "set":
            measure_args = measure_set.args() if measure_set.items else []
        measures: dict[str, str] = {}
        for argument in measure_args:
            if len(argument) != 1 or not (measure := _bare_measure_name(argument[0])):
                raise ValueError("NonEmpty over a ranked set requires an explicit set of measures.")
            measures[argument[0].text] = measure
        if empty:
            return set()
        return {
            member
            for ref, measure in measures.items()
            for member, value, _ in await presence_of(
                measure_context([measure], over_crossjoin=over_crossjoin), set_expr, ref,
            )
            if value is not None
        }

    members = await rank_count_by_cell(
        measure_context([spec.measure], ranking=True), rank_set, call.args()[2][0].text, values_of,
        count=spec.count, descending=spec.descending,
    )

    for parent, inner in ranked_wrappers:
        name = parent.name.casefold()
        if name == "distinct":
            members = list(dict.fromkeys(members))
        elif name == "addcalculatedmembers":
            if calculated_hierarchies:
                ranked_hierarchies = {
                    parse_member_uname(_normalize_wire_mdx(member, dimensions_meta, hierarchy_defs))[0].casefold()
                    for member in members
                }
                if (
                    len(ranked_hierarchies) != 1
                    or "" in ranked_hierarchies | calculated_hierarchies
                    or ranked_hierarchies & calculated_hierarchies
                ):
                    raise ValueError(
                        "AddCalculatedMembers cannot establish that calculated dimension members leave the ranked set unchanged."
                    )
        elif name == "nonempty":
            present = await non_empty_members(parent, _as_set(members), empty=not members)
            members = [member for member in members if member in present]
        else:
            expr = statement[parent.start:inner.start] + _as_set(members) + statement[inner.end:parent.end]
            if name == "filter":
                condition = parent.args()[1]
                measure_names = {
                    measure for node in condition for measure in _mdx_measure_refs_any_form(node.text)
                }
                if (
                    any(measure.casefold() in declared for measure in measure_names)
                    or _filter_spec_from_condition(condition, measure_names) is None
                ):
                    raise ValueError("Filter over a ranked set requires an independent model measure predicate.")
                if members:
                    selected = set(await evaluate(expr, False))
                    members = [member for member in members if member in selected]
            else:
                # Reduce positions here so an enclosing NonEmpty sees the sliced set.
                reduced_position = await reduce_set_position_functions(
                    f"SELECT {expr} ON 0 FROM [cube]", evaluate,
                )
                sliced_members = _enumerated_tuples(_mdx_axis_expr(reduced_position, 0))
                if sliced_members is None:
                    raise ValueError(f"{parent.name} could not be evaluated over the ranked set.")
                members = sliced_members
        replacement_span = parent
    # A supported CrossJoin or wrapper over an empty set yields an empty axis.
    if not members and not any(axis.raw_expr == root.text for axis in parsed.axes):
        raise ValueError("An empty TopCount/BottomCount cannot be expanded in this axis expression.")
    if not members:
        replacement_span = root
    from src.dax.mdx_execute import crossjoin_axis_domains

    member_set = _as_set(members)
    ranked_members = {}
    if members:
        # The axis renderer uses canonical identities even when a wrapper
        # controls the order of the resulting positions.
        normalized_set = _normalize_wire_mdx(
            f"SELECT {member_set} ON 0 FROM [cube]", dimensions_meta, hierarchy_defs,
        )
        ranked_members = {member: rank for rank, member in enumerate(
            _enumerated_tuples(_mdx_axis_expr(normalized_set, 0)) or []
        )}
    selected_positions = None
    if outer_non_empty is not None:
        parent, inner = outer_non_empty
        join = statement[inner.start:replacement_span.start] + member_set + statement[replacement_span.end:inner.end]
        if ranked_members and "hierarchize" in wrappers:
            normalized_join = _normalize_wire_mdx(
                f"SELECT {join} ON 0 FROM [cube]", dimensions_meta, hierarchy_defs,
            )
            if _mdx_measure_refs_any_form(join) or not crossjoin_axis_domains(
                _mdx_axis_expr(normalized_join, 0), ranked_members,
                calc_members=parse_calc_members(parse_mdx_statement(normalized).with_members) if calculated_hierarchies else (),
            ):
                raise ValueError("NonEmpty over a ranked CrossJoin requires independently resolved member sets.")
        selected = await non_empty_members(parent, join, empty=not members, over_crossjoin=True)
        if members:
            axis = next((axis for axis in (0, 1) if _mdx_axis_expr(statement, axis) == root.text), None)
            if axis is None:
                raise ValueError("NonEmpty over a ranked CrossJoin requires a known axis.")
            # A NonEmpty subset can be correlated across hierarchies. Keep
            # the translated product and select its exact response positions.
            selected_positions = (axis, {tuple(_tuple_members(member)) for member in selected})
            replacement_span, member_set = parent, join
    reduced = statement[:replacement_span.start] + member_set + statement[replacement_span.end:]
    return reduced, ranked_members, selected_positions


def _measure_ref_name(node: MdxNode) -> str | None:
    """``m`` when *node* is a reference starting ``[Measures].[m]``, else None."""
    if node.kind != "ref" or len(node.segments) < 2:
        return None
    ns, name = node.segments[0], node.segments[1]
    if ns.kind != "name" or ns.text.lower() != "measures" or name.kind != "name":
        return None
    return name.text


def _bare_measure_name(node: MdxNode) -> str | None:
    """``m`` when *node* is exactly ``[Measures].[m]`` (nothing after it)."""
    if node.kind == "ref" and len(node.segments) == 2:
        return _measure_ref_name(node)
    return None


_FILTER_CMP_OPS = frozenset({">=", "<=", "<>", ">", "<", "="})


def _extract_filter_spec(
    axis_text: str, measure_names: set[str],
) -> _FilterSpec | None:
    """Extract ``Filter(set, [Measures].[M] op value [AND|OR ...])``.

    Bug-8960: every ``Filter()`` call is examined (``_iter_mdx_filter_calls``,
    the same call list the consumption audit uses), not only the first, so
    ``Filter(Filter(set, <value cond>), <label cond>)`` translates like the
    reverse nesting. The first call whose condition translates is returned,
    with its ``call_span`` recorded for the audit.

    Captures *every* measure-threshold predicate inside that call's condition
    argument and the single AND/OR that joins them, mirroring the compiler's
    output (`shared.named_list_compiler._compile_filter`). Bare and paren-wrapped
    operands render as ``AGG(m) op value``; a ``CoalesceEmpty([Measures].[m], d)
    op value`` operand is captured with its default so the HAVING renders
    ``COALESCE(AGG(m), d) op value`` and preserves MDX's empty/null semantics
    (Bug-5523). Returns ``None`` (deferring to the fail-loud guard in
    ``_mdx_to_sql``) whenever the whole condition cannot be translated
    faithfully — unknown measure, a mixed AND/OR body, or anything in the
    condition that is not a supported predicate, ``AND``/``OR`` or parentheses —
    so no condition is ever silently dropped or mistranslated.
    """
    for call in _iter_mdx_filter_calls(axis_text):
        if not call.cond_nodes:
            continue
        spec = _filter_spec_from_condition(call.cond_nodes, measure_names)
        if spec is not None:
            spec.call_span = call.call_span
            return spec
    return None


def _filter_spec_from_condition(
    cond_nodes: Sequence[MdxNode], measure_names: set[str],
) -> _FilterSpec | None:
    """Translate one ``Filter()`` condition argument (see ``_extract_filter_spec``).

    Bug-8721 (L18): read from the parsed condition, not from text. The
    condition must consist ONLY of supported predicates, ``AND``/``OR`` and
    parentheses (the Bug-5523 whole-condition rule): any other element — a
    coalesce on a non-measure, an unhandled scalar function, an extra
    comparison, a string-valued predicate, a stray member reference — makes the
    whole Filter() untranslatable.

    A predicate is ``<operand> <comparison> <number>`` where the operand is
    ``[Measures].[m]``, the same wrapped only in parentheses (``([Measures].[m])``
    — a parenthesis group is identical to its inner reference, Bug-5505), or
    ``CoalesceEmpty([Measures].[m], <number>)``. A function-wrapped operand other
    than CoalesceEmpty is NOT unwrapped: it changes the measure's empty/null
    semantics. A bare or paren-wrapped predicate needs an unsigned threshold.
    """
    known = {n.lower() for n in measure_names}
    coalesce: list[_FilterCond] = []
    bare: list[_FilterCond] = []
    joiners: set[str] = set()

    def _is_known(meas: str) -> bool:
        return meas.lower() in known or meas in measure_names

    def _paren_wrapped_measure(node: MdxNode) -> str | None:
        while node.kind == "group" and len(node.items) == 1:
            node = node.items[0]
        return _bare_measure_name(node)

    def _coalesce_operand(node: MdxNode) -> tuple[str, str] | None:
        if node.kind != "call" or node.name.lower() != "coalesceempty":
            return None
        args = node.args()
        if len(args) != 2 or len(args[0]) != 1 or len(args[1]) != 1:
            return None
        meas = _bare_measure_name(args[0][0])
        default = args[1][0]
        if meas is None or default.kind != "number":
            return None
        return meas, default.text

    def _scan(level: Sequence[MdxNode]) -> bool:
        level = _split_joiner_calls(level)
        i = 0
        while i < len(level):
            node = level[i]
            if node.kind == "name" and node.name.upper() in ("AND", "OR"):
                joiners.add(node.name.upper())
                i += 1
                continue
            cmp_ = level[i + 1] if i + 1 < len(level) else None
            val = level[i + 2] if i + 2 < len(level) else None
            # Bug-11508: ``Not IsEmpty([Measures].[m])`` keeps the members whose
            # cell has a value: the aggregate is not NULL. Excel's Top 10 filter
            # ranks only those members.
            if node.kind == "name" and node.name.upper() == "NOT":
                tested = _is_empty_operand(cmp_) if cmp_ is not None else None
                if tested is None or not _is_known(tested):
                    return False
                bare.append(_FilterCond(tested.strip(), "IS NOT", "NULL"))
                i += 2
                continue
            has_cmp = (
                cmp_ is not None and cmp_.kind == "op" and cmp_.text in _FILTER_CMP_OPS
                and val is not None and val.kind == "number"
            )
            co = _coalesce_operand(node)
            if co is not None and has_cmp:
                meas, default = co
                if not _is_known(meas):
                    return False
                coalesce.append(_FilterCond(
                    meas.strip(), cmp_.text, val.text, coalesce_default=default,
                ))
                i += 3
                continue
            meas = _paren_wrapped_measure(node)
            if meas is not None and has_cmp and not val.text.startswith("-"):
                if not _is_known(meas):
                    return False
                bare.append(_FilterCond(meas.strip(), cmp_.text, val.text))
                i += 3
                continue
            if node.kind == "group":
                if not _scan(node.items):
                    return False
                i += 1
                continue
            return False
        return True

    if not _scan(cond_nodes):
        return None
    # CoalesceEmpty predicates first, then bare ones (each in text order).
    conditions = coalesce + bare
    if not conditions:
        return None
    # The compiler uses a single joiner for the whole filter. Reject a body that
    # mixes AND and OR (operator precedence cannot be expressed by one flat
    # HAVING) so the translation never changes the set's membership semantics.
    if joiners == {"AND", "OR"}:
        return None
    logic = "OR" if joiners == {"OR"} else "AND"
    return _FilterSpec(conditions=conditions, logic=logic)


def _is_empty_operand(node: MdxNode) -> str | None:
    """``m`` when *node* is ``IsEmpty([Measures].[m])``, else None."""
    if node.kind != "call" or node.name.lower() != "isempty":
        return None
    args = node.args()
    if len(args) != 1 or len(args[0]) != 1:
        return None
    return _bare_measure_name(args[0][0])


def _split_joiner_calls(level: Sequence[MdxNode]) -> list[MdxNode]:
    """Read ``AND (...)`` / ``OR (...)`` as a joiner followed by a parenthesis.

    The grammar parses an identifier directly followed by ``(`` as a function
    call, so ``a > 5 OR (b < 2)`` arrives as a "call" named OR.
    """
    out: list[MdxNode] = []
    for node in level:
        if node.kind == "call" and node.name.upper() in ("AND", "OR"):
            out.append(MdxNode("name", node.start, node.start + len(node.name),
                               node.name, name=node.name))
            out.append(MdxNode("group", node.inner[0] - 1, node.end,
                               node.text[len(node.name):].lstrip(),
                               items=node.items, inner=node.inner))
        else:
            out.append(node)
    return out


def _count_mdx_function_calls(axis_text: str, func_names: tuple[str, ...]) -> int:
    """Count calls of the named MDX functions in *axis_text* (case-insensitive).

    Used to detect TopCount/BottomCount calls that the narrow single-spec
    extractor cannot translate (composite first argument, a second occurrence).
    When the count exceeds what was extracted the caller must fail loud rather
    than silently run an over-complete result set (F-002-05).

    Bug-8721 (L18): counted from the parsed expression, so a name inside a
    [bracketed name], a literal or a comment is not a call (Bug-8957). When the
    text does not parse, every occurrence of the name counts, so the caller
    refuses rather than guesses.

    ``Filter()`` does not use this counter: counting calls against a count of
    extracted specs is exactly the Bug-8926 hole. Filter consumption is tracked
    per call SPAN via ``_iter_mdx_filter_calls``.
    """
    if not axis_text:
        return 0
    wanted = {n.lower() for n in func_names}
    expr = parse_mdx_expression(axis_text)
    kinds = ("call", "name") if expr.has_error else ("call",)
    return sum(1 for n in expr.walk() if n.kind in kinds and n.name.lower() in wanted)


class _LabelFilterSpec:
    """The four predicate fields of a translatable label filter.

    Position-free: this is the render input for ``_label_filter_to_sql`` and
    nothing else. The occurrence evidence the axis audit needs lives on
    ``_AppliedLabelFilter``, which is the only type the production paths build.
    """

    __slots__ = ("dim_ref", "operation", "value", "negated")

    def __init__(self, dim_ref: str, operation: str, value: str, negated: bool) -> None:
        self.dim_ref = dim_ref
        self.operation = operation
        self.value = value
        self.negated = negated




# Set functions that choose members from their set argument; a hierarchy
# DrilldownLevel inside one cannot be collapsed to its deepest level.
_ROLLUP_COLLAPSING_CALLS = frozenset({
    "filter", "topcount", "bottomcount", "toppercent", "bottompercent",
    "topsum", "bottomsum",
})


def _rollup_collapsing_call(axis_text: str, has_drilldown_rollup) -> str | None:
    """The first such call whose text holds a hierarchy DrilldownLevel chain."""
    expr = parse_mdx_expression(axis_text)
    if expr.has_error:
        return None
    for node in expr.walk():
        if (
            node.kind == "call"
            and node.name.casefold() in _ROLLUP_COLLAPSING_CALLS
            and has_drilldown_rollup(axis_text[node.start:node.end])
        ):
            return node.name
    return None




# The only two enclosing constructs under which sibling set expressions compose
# CONJUNCTIVELY, which is what AND-joining their rendered WHERE clauses means:
#   CrossJoin(A, B) — the cartesian product of A and B.
#   Filter(set, cond) — the label call sits in the SET argument of an outer
#       Filter, so the outer condition restricts the already-restricted set.
# Everything else with more than one top-level element is refused, including a
# name this guard does not recognise. A whitelist fails CLOSED; a blacklist of
# known-OR combiners would fail OPEN on the first combiner nobody listed.
_CONJUNCTIVE_SET_COMBINERS = frozenset({"crossjoin", "filter"})


def _assert_label_filters_not_set_combined(
    axis_text: str,
    applied: Sequence[_AppliedLabelFilter],
) -> None:
    """Refuse a label filter that is COMBINED with other set elements.

    Finding XMLA-LF-B1 (challenger round 2). The Bug-8926 guard proved that each
    ``Filter()`` call's condition was consumed completely — consumption per
    SYNTACTIC UNIT. It said nothing about how the units are combined, so

        Union(Filter([R].[R].Members, Left(...) = "US"),
              Filter([R].[R].Members, Right(...) = "East"))

    translated both calls and then AND-joined both rendered clauses. MDX
    ``Union`` means OR: the query silently returned a SUBSET of the requested
    rows. One label filter is enough to be wrong:
    ``Union(Filter(...), {[R].[R].&[E]})`` OR-combines a rendered LIKE with an
    enumerated member, and the two are then AND-joined into a smaller result.

    Consumption must be proven for the WHOLE axis expression, not for each
    syntactic unit in isolation. Rendering true OR semantics is a larger change
    (the clause list is flat and globally AND-joined); until it exists,
    refusing is the only correct answer.

    Bug-8721 (L18): the enclosing calls, sets and parentheses of each label
    ``Filter()`` call come from the MDX parser.
    """
    if not applied:
        return
    expr = parse_mdx_expression(axis_text)
    if expr.has_error:
        raise ValueError(
            "The axis expression around a label filter could not be parsed, so "
            "how the filter combines with the rest of the axis cannot be proven."
        )
    # Bug-8961: the infix set operators ``+`` (union) and ``-`` (except) beside a
    # label-filter call in the same set element are refused like Union().
    # ``*`` (CrossJoin) composes conjunctively and stays supported.
    for lf in applied:
        start, end = lf.filter_call_span
        chain = expr.enclosing(start, end)
        level = chain[-1].items if chain else expr.nodes
        segment: list[MdxNode] = []
        for node in level:
            if node.kind == "comma":
                if segment and any(n.start == start and n.end == end for n in segment):
                    break
                segment = []
                continue
            segment.append(node)
        for node in segment:
            if node.kind == "op" and node.text in ("+", "-"):
                raise ValueError(
                    f"Unsupported MDX set combination on an axis: the label "
                    f"filter on {lf.dim_ref} is combined with another set by "
                    f"the '{node.text}' operator. A set union ('+') or "
                    f"difference ('-') is not an AND of the filters, and the "
                    f"gateway can only AND the rendered filter clauses "
                    f"together, which would silently return too few rows. "
                    f"Express each label filter over its own set instead — "
                    f"nested Filter() calls or CrossJoin() are supported."
                )
    for lf in applied:
        start, end = lf.filter_call_span
        for container in reversed(expr.enclosing(start, end)):
            if not container.has_top_level_comma():
                continue
            if container.kind == "call" and container.name.lower() in _CONJUNCTIVE_SET_COMBINERS:
                continue
            if container.kind == "call":
                combiner = f"{container.name}()"
            elif container.kind == "set":
                combiner = "{}()"
            else:
                combiner = "{...}"
            raise ValueError(
                f"Unsupported MDX set combination on an axis: the label filter "
                f"on {lf.dim_ref} is combined with other set elements by "
                f"{combiner}. A set combination such as Union() or a "
                f"multi-element set literal means OR, but the gateway can only "
                f"AND the rendered filter clauses together, which would "
                f"silently return too few rows. Express each label filter over "
                f"its own set instead — nested Filter() calls or CrossJoin() "
                f"compose conjunctively and are supported."
            )


@dataclass(frozen=True)
class _AppliedLabelFilter:
    """Occurrence-bound proof that ONE axis label predicate was translated.

    Bug-8925. The enumerated-member audit rejects any ``[Dim].[Hier].<member>``
    reference on a ROWS/COLUMNS axis that produced no filter. A label filter's
    ``[Dim].[Hier].CurrentMember.Name`` reference matches that grammar but is
    restricted through a DIFFERENT channel (a rendered ``LIKE`` clause), so the
    audit faulted the whole Execute and the shipped Excel "Label Filter" feature
    was unavailable.

    The evidence handed to the audit is a SPAN, never a dimension name. The audit
    exempts exactly the bracket reference contained in a proven translated
    context; a second ``.CurrentMember`` occurrence — even on the same dimension
    — remains subject to rejection. A global ``.CurrentMember`` token exemption
    and a dimension-level exemption are both unsafe and deliberately absent:
    ``Filter([R].[R].Members, Left(...) = "US" AND UnsupportedFn(
    [R].[R].CurrentMember.Name))`` would excuse BOTH references when only one was
    translated.

    ``context_text`` pins the string identity of ``context_span``. The span is
    only meaningful against the exact string it was computed from; if extraction
    ran on one axis string and the audit iterates another (normalized, stripped,
    re-concatenated), every span is silently wrong — and a wrong span grants a
    spurious EXEMPTION, the unsafe direction. The audit re-slices and compares,
    and fails closed on a mismatch.

    ``sql_clause`` is rendered BEFORE this record exists: "recognised" never
    bypasses the audit. The same string is what the SQL builder appends, so the
    exemption is a proof — this exact reference already produced this predicate.
    """

    dim_ref: str
    operation: str
    value: str
    negated: bool
    context_span: tuple[int, int]
    context_text: str
    filter_call_span: tuple[int, int]
    sql_clause: str


def _label_member_ref(node: MdxNode) -> tuple[str, str | None] | None:
    """``(dim, hierarchy)`` when *node* is ``[Dim](.[Hier]).CurrentMember.Name``."""
    if node.kind != "ref":
        return None
    segs = node.segments
    if len(segs) not in (3, 4) or any(s.kind != "name" for s in segs[:-2]):
        return None
    if [s.kind for s in segs[-2:]] != ["ident", "ident"]:
        return None
    if segs[-2].text.lower() != "currentmember" or segs[-1].text.lower() != "name":
        return None
    names = [s.text for s in segs[:-2]]
    if any(not n for n in names):
        return None
    return names[0], (names[1] if len(names) == 2 else None)


def _label_operand(node: MdxNode) -> tuple[MdxNode, bool]:
    """``(<ref>, True)`` for ``UCase(<ref>)``, else ``(node, False)``.

    Bug-12846: Excel can compare the upper-cased caption. Label filters compare
    case-insensitively, which equals ``UCase(name) op "VALUE"`` only when the
    value is upper case; the caller refuses any other value.
    """
    if node.kind == "call" and node.name.casefold() == "ucase":
        args = node.args()
        if len(args) == 1 and len(args[0]) == 1 and _label_member_ref(args[0][0]) is not None:
            return args[0][0], True
    return node, False


def _quoted_value(node: MdxNode) -> str | None:
    """The decoded text of an MDX string literal, either quote kind; else ``None``."""
    if node.kind == "string" and len(node.text) >= 2 and node.text[0] == node.text[-1]:
        return decode_mdx_string(node.text)
    return None


def _match_label_condition(
    cond_nodes: Sequence[MdxNode],
) -> tuple[str, str | None, str, str, bool, MdxNode] | None:
    """Match one ``Filter()`` condition against the supported label shapes.

    Returns ``(dim, hierarchy, operation, value, negated, ref_node)`` or ``None``
    when the condition is not EXACTLY one supported label predicate (Bug-8925/
    Bug-8926: the whole condition must be the predicate; a predicate buried
    inside a composite condition is not translated):

    - ``Left|Right(<ref>, <n>) = | <> "<value>"``
    - ``InStr(<ref>, "<value>") > | = 0``

    where ``<ref>`` is ``[Dim](.[Hier]).CurrentMember.Name``.

    The Left/Right character count must equal the literal's length.
    ``Left(name, 2) = "USA"`` is unsatisfiable in MDX — a 2-character prefix
    cannot equal a 3-character literal — yet rendered as ``LIKE 'usa%'`` it
    returned rows. A disagreeing count is rejected rather than reinterpreted.
    """
    if len(cond_nodes) != 3:
        return None
    call, op, rhs = cond_nodes
    operand, upper = _label_operand(call)
    direct = _label_member_ref(operand)
    if direct is not None and op.kind == "op" and op.text in {"=", "<>"}:
        value = _quoted_value(rhs)
        if value is not None and (not upper or value == value.upper()):
            return direct[0], direct[1], "equals", value, op.text == "<>", operand
    if call.kind != "call" or op.kind != "op":
        return None
    fn = call.name.lower()
    args = call.args()
    if len(args) != 2 or len(args[0]) != 1 or len(args[1]) != 1:
        return None
    operand, upper = _label_operand(args[0][0])
    ref = _label_member_ref(operand)
    if ref is None:
        return None
    dim, hier = ref
    if fn in ("left", "right"):
        value = _quoted_value(rhs)
        count = args[1][0]
        if value is None or op.text not in ("=", "<>") or (upper and value != value.upper()):
            return None
        if count.kind != "number" or not count.text.isdigit() or int(count.text) != len(value):
            return None
        operation = "begins_with" if fn == "left" else "ends_with"
        return dim, hier, operation, value, op.text == "<>", operand
    if fn == "instr":
        value = _quoted_value(args[1][0])
        if value is None or op.text not in (">", "=") or rhs.kind != "number" or rhs.text != "0":
            return None
        if upper and value != value.upper():
            return None
        return dim, hier, "contains", value, op.text == "=", operand
    return None










def _translate_label_filter_calls(
    axis_text: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
    quote_fn: Callable[[str], str],
) -> list[_AppliedLabelFilter]:
    """Translate every ``Filter()`` call that is EXACTLY one label predicate.

    THE single label-filter translator. The main SQL path, the subtotal/grain
    path and the AVG/COUNT_DISTINCT re-query path all consume this one output, so
    a variant supported by one of them can never be silently ignored by another.

    Contract: one exact supported label predicate per ``Filter()`` call. Multiple
    label filters stay supported when the client expresses them as separate or
    nested calls (they compose conjunctively, which is what ``AND``-joining the
    rendered clauses means). A COMPOSITE condition inside one call — including
    ``Left(...) = "US" OR Right(...) = "East"`` and
    ``Left(...) = "US" AND [Measures].[Sales] > 100`` — is NOT translated here;
    it leaves the call unconsumed and the caller's consumption audit fails the
    Execute closed. Boolean semantics inside one call are not implemented, and
    guessing them is exactly the Bug-8926 wrong-numbers fault.

    Finding XMLA-LF-B2 (challenger round 2): the condition's dimension must ALSO
    be the dimension of the SET being iterated. ``Filter([Product].[Product]
    .Members, Left([Region].[Region].CurrentMember.Name, 2) = "US")`` iterates
    products while testing the region current member, which comes from the
    surrounding query context — it is not the iterated member at all. A set
    argument that does not provably resolve to exactly the condition's dimension
    is refused, including one that cannot be resolved at all: "could not parse
    it" is never a reason to accept.

    A call is skipped (left unconsumed, therefore rejected upstream) when the
    condition is not an exact label predicate, the character count disagrees with
    the literal, the dimension/hierarchy does not resolve to a known dimension,
    the set argument's dimension does not resolve or does not agree with the
    condition's, or the SQL clause does not render.
    """
    applied: list[_AppliedLabelFilter] = []
    for call in _iter_mdx_filter_calls(axis_text):
        if not call.cond_nodes:
            continue
        matched = _match_label_condition(call.cond_nodes)
        if matched is None:
            continue
        dim_part, hier_part, operation, value, negated, ref_node = matched
        dim_ref = _resolve_label_filter_dim(
            dim_part, hier_part, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        if not dim_ref or dim_ref not in dim_names:
            continue
        set_dim = _resolve_filter_set_dimension(
            call.set_nodes, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        if set_dim is None or set_dim != dim_ref:
            continue
        # Render BEFORE the evidence exists. "Recognised" must never bypass the
        # audit; only a successfully rendered clause earns the exemption.
        sql_clause = _label_filter_to_sql(
            _LabelFilterSpec(dim_ref, operation, value, negated), quote_fn,
        )
        if not sql_clause:
            continue
        start, end = ref_node.start, ref_node.end
        applied.append(_AppliedLabelFilter(
            dim_ref=dim_ref,
            operation=operation,
            value=value,
            negated=negated,
            context_span=(start, end),
            context_text=axis_text[start:end],
            filter_call_span=call.call_span,
            sql_clause=sql_clause,
        ))
    return applied






def _label_filter_to_sql(spec: _LabelFilterSpec, quote_fn) -> str:
    """Convert a label filter spec to a SQL WHERE clause fragment.

    Bug-6938 / Bug-6635: the string-LITERAL body routes through the sanctioned
    ``_ql()`` (``connector_qualify.quote_literal``) path — no hand-rolled
    ''-doubling. The LIKE-PATTERN metacharacters (``%`` ``_``) and the ESCAPE
    character (``\\``) still have to be escaped explicitly BEFORE the literal is
    formed: ``quote_literal`` handles string-literal quoting only, not LIKE
    wildcard semantics, and there is no shared LIKE-metachar helper. On
    PostgreSQL (standard-conforming strings) ``_ql`` doubles ``'`` and preserves
    ``\\`` verbatim, so the ``\\``-doubled metachars survive into the pattern and
    are consumed by ``ESCAPE '\\'`` — matching a literal ``%`` / ``_`` / ``\\``.
    """
    col = f"LOWER({quote_fn(spec.dim_ref)})"
    if spec.operation == "equals":
        op = "<>" if spec.negated else "="
        return f"{col} {op} LOWER({_ql('postgresql', spec.value)})"
    # Bug-8959: fold the pattern with the SOURCE's LOWER(), the same function
    # applied to the column, never Python's str.lower(): the two disagree on
    # non-ASCII text (for example "İ"), so a label filter could miss matches.
    like_safe = (
        spec.value
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    op = "NOT LIKE" if spec.negated else "LIKE"
    if spec.operation == "begins_with":
        pattern = f"{like_safe}%"
    elif spec.operation == "ends_with":
        pattern = f"%{like_safe}"
    else:
        pattern = f"%{like_safe}%"
    quoted = _ql("postgresql", pattern)
    return f"{col} {op} LOWER({quoted}) ESCAPE '\\'"


def _dimension_is_time(dim_meta: dict[str, Any]) -> bool:
    return bool(
        dim_meta.get("is_time_dim")
        or str(dim_meta.get("dimension_kind") or "").strip().lower() == "time"
        or dim_meta.get("time_grain")
    )


def _lne_measures_for_mdx(
    mdx_measures: list[str],
    measures_meta: list[dict[str, Any]],
    measure_canonical: dict[str, str],
) -> list[str]:
    requested = {measure_canonical.get(m.lower(), m) for m in mdx_measures}
    lne: list[str] = []
    for m in measures_meta:
        name = m.get("name", "")
        if name not in requested:
            continue
        # Bug-10617: a semi-additive measure is sent bare and the router
        # applies its period rule at the requested grain. Only a bare
        # LAST_NON_EMPTY ``default_agg`` tag without a semi-additive
        # behaviour is collected here — a legacy shape the model service no
        # longer saves, which ``_mdx_to_sql`` refuses (Bug-11186).
        if gateway_measure_agg(m) == "LAST_NON_EMPTY":
            lne.append(name)
    return lne


def _plain_crossjoin_level_paths(statement, dimensions_meta, hierarchy_meta):
    """Declared ancestor-to-leaf keys for flat multi-level CrossJoin axes."""
    from src.dax.mdx_execute import (
        _extract_all_member_filters, _flat_axis_level_identity, _hierarchy_level_dims,
        plain_crossjoin_hierarchies,
    )

    for axis in statement.axes:
        hierarchies = plain_crossjoin_hierarchies(axis.raw_expr)
        if not hierarchies:
            continue
        filters = _extract_all_member_filters(axis.raw_expr)
        for hierarchy in hierarchies:
            alias = parse_mdx_expression(hierarchy).nodes[0].segments[0].text
            level, _, multi, _ = _flat_axis_level_identity(
                hierarchy, alias, filters.get(hierarchy), dimensions_meta, hierarchy_meta,
            )
            if multi:
                yield _hierarchy_level_dims(hierarchy, level, dimensions_meta, hierarchy_meta)


def _mdx_to_sql(
    mdx: str,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_meta: list[dict[str, Any]] | None = None,
    model_slug: str = "",
    subtotal_hierarchies: list | None = None,
    constant_measure_names: set[str] | None = None,
    calc_members: list[Any] | None = None,
    relative_context_mode: str | None = None,
    undefined_measures: frozenset[str] = frozenset(),
    empty_cell_measures: frozenset[str] = frozenset(),
    refuse_displayed_undefined: bool = False,
    calculation_coordinates: dict[str, list[Any]] | None = None,
    calculation_dimensions: list[str] | None = None,
    report_filters: tuple[dict[str, list[str]], dict[str, list[str]]] | None = None,
) -> tuple[str, str]:
    """
    Translate an MDX statement from Excel into SQL for the query-router.

    Returns (sql_string, protocol).
    Protocol is "jdbc" so the query-router uses its SQL parser.

    ``undefined_measures`` (lower-case names) are measures the query-router
    reported as having no value at this statement's grain (Bug-10945). They
    stay part of the statement but are not asked for; the caller leaves their
    cells empty. With nothing else to ask the SQL is empty.

    With ``refuse_displayed_undefined`` a measure of that list which the
    statement itself displays (it is named on an axis or in the slicer, not
    only read by a calculated member) raises :class:`DisplayedMeasureUndefined`
    (Bug-10966): the statement cannot be answered.

    ``empty_cell_measures`` (lower-case names, part of ``undefined_measures``)
    are the ones the router reports as shown above the level they compare by.
    The report holds a period, so they are never refused for being displayed:
    their cells are empty.
    """
    # Build lookup for measure aggregation types (case-insensitive)
    measure_agg: dict[str, str] = {}
    measure_names: set[str] = set()
    measure_canonical: dict[str, str] = {}
    for m in measures_meta:
        name = m.get("name", "")
        measure_names.add(name)
        measure_canonical[name.lower()] = name
        measure_agg[name] = gateway_measure_agg(m)

    (
        dim_names,
        hierarchy_level_dim_map,
        hierarchy_default_dim_map,
    ) = _build_hierarchy_dimension_map(dimensions_meta, hierarchy_meta or [])

    from src.dax.cube_model import build_cube_dimensions, is_standalone_attribute
    from src.dax.subtotal_engine import (
        rewrite_drilldown_level_hierarchy_all,
        strip_all_level_sets,
    )

    _standalone_attribute_names = {
        str(d.get("name") or "")
        for d in build_cube_dimensions(dimensions_meta, hierarchy_meta or [])
        if d.get("name") and is_standalone_attribute(d)
    }
    cleaned = (mdx or "").strip()
    cleaned = rewrite_drilldown_level_hierarchy_all(
        cleaned,
        hierarchy_meta or [],
        hierarchy_level_dim_map,
        _standalone_attribute_names,
    )
    # Bug-8721 (L18): axes, slicers and filters are read from the MDX parser,
    # so a statement it cannot read is refused, never guessed at.
    parsed_statement = _parse_mdx_without_comments(cleaned)
    if parsed_statement.has_error:
        raise ValueError(_MDX_UNPARSEABLE)
    if calc_members is None:
        if parsed_statement.with_members:
            from src.dax.mdx_calc_members import parse_calc_members

            calc_members = parse_calc_members(parsed_statement.with_members)
        else:
            calc_members = []

    # Extract subselect filter members (Excel slicer pattern), supports nesting:
    #   FROM (SELECT {members} ON 0 FROM (SELECT ... FROM [cube]))
    report_filters = report_filters if report_filters is not None else _mdx_report_filter_scope(
        cleaned, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
    )
    subselect_filters = report_filters[1]
    subselect_wheres = _mdx_subselect_where_texts(cleaned)
    # Validate every nested subselect axis from the parser's structured chain.
    # The translator already reads the outer axes and the subselect filters from
    # this same ParsedMDX; rewriting `FROM (...)` text here only discarded syntax
    # the parser can now represent and depended on a second FROM scanner.
    subselect_levels: list[ParsedMDX] = []
    subselect = parsed_statement.subselect
    while subselect is not None:
        subselect_levels.append(subselect)
        subselect = subselect.subselect
    for subselect in reversed(subselect_levels):
        for subselect_axis in subselect.axes:
            subselect_axis_expr = subselect_axis.raw_expr
            if not subselect_axis_expr:
                continue
            # The members left out are read completely (Bug-19519); check the rest.
            _, subselect_axis_expr = _excluded_member_selection(
                subselect_axis_expr, dim_names, hierarchy_level_dim_map or {}, hierarchy_default_dim_map or {},
            )
            if not subselect_axis_expr:
                continue
            _check_unsupported_mdx_constructs(
                subselect_axis_expr, "subselect", allow_range=True,
                # Bug-10924: an Excel Timeline's date range is a Filter() the
                # subselect filter extraction reads; any other Filter() is
                # still refused here.
                allow_filter=_only_date_range_filter_calls(
                    subselect_axis_expr, dim_names,
                    hierarchy_level_dim_map, hierarchy_default_dim_map,
                ),
            )

    # Extract axis expressions and WHERE/slicer
    # Bug-9776: an ``[H].[(All)].Members`` set is the single All member and
    # adds no GROUP BY dimension.
    _raw_axes = _mdx_axis_expr(cleaned, 0) + " " + _mdx_axis_expr(cleaned, 1)
    col_expr = strip_all_level_sets(_mdx_axis_expr(cleaned, 0))   # ON COLUMNS / ON 0
    row_expr = strip_all_level_sets(_mdx_axis_expr(cleaned, 1))   # ON ROWS / ON 1
    _all_level_only = (col_expr + " " + row_expr) != _raw_axes
    where_expr = _mdx_where_expr(cleaned)
    def _q(name: str) -> str:
        return _qi("postgresql", name)

    def _group_value_sql(canon: str, agg: str) -> str:
        """A measure's value for the group, for HAVING and the Top N sort."""
        if agg == SEMI_ADDITIVE_AGG:
            # Bug-10656: bare, like the SELECT item (Bug-10617). The router
            # reads a bare semi-additive measure as the value it returns for
            # the group (the period rule over per-date totals); ``SUM(m)``
            # would test the sum of every balance row instead.
            return _q(canon)
        return aggregate_sql(agg, _q(canon))

    # Extract TopCount/BottomCount/Filter before validation so we can
    # translate them to SQL instead of rejecting them.
    #
    # Bug-8925/Bug-8926: ``axis_text`` is built ONCE here and is the only string
    # the label-filter translator and the axis member audit ever see. The
    # translation evidence handed to the audit is a set of character SPANS, and a
    # span is only meaningful against the exact string it was measured on — so
    # the two sides must not independently re-derive "the axis text".
    axis_text = col_expr + " " + row_expr
    topn_spec = _extract_topn_spec(axis_text)
    filter_spec = _extract_filter_spec(axis_text, measure_names)
    applied_label_filters = _translate_label_filter_calls(
        axis_text, dim_names,
        hierarchy_level_dim_map, hierarchy_default_dim_map,
        quote_fn=_q,
    )

    # F-002-05: the single-spec extractors above match only the first, simple
    # TopCount/BottomCount/Filter shape. A composite first argument
    # (TopCount(CrossJoin(...), N, ...)) or a SECOND occurrence is NOT consumed
    # and would otherwise pass validation and run WITHOUT the intended LIMIT /
    # HAVING — an over-complete result that looks like a working filter. Detect
    # every occurrence and fail loud on anything the translator did not consume,
    # honouring this module's fail-loud policy (Bug-490).
    topn_calls = _count_mdx_function_calls(axis_text, ("TopCount", "BottomCount"))
    topn_consumed = 1 if topn_spec is not None else 0
    if topn_calls > topn_consumed:
        raise ValueError(
            "Unsupported TopCount/BottomCount usage on an axis. An axis takes one "
            "TopCount or BottomCount over one set of members, such as "
            "<level>.Members, with a whole-number count and a measure. It cannot "
            "rank a list of members, a NonEmpty() or a CrossJoin(). For a list or "
            "a NonEmpty() use Head(Order(<set>, <measure>, BDESC), <count>), or "
            "BASC for BottomCount."
        )
    # Bug-11508: no percent or running-sum ranking is translated. Without this
    # refusal the call was dropped and every member came back.
    if _count_mdx_function_calls(
        axis_text, ("TopPercent", "BottomPercent", "TopSum", "BottomSum"),
    ):
        raise ValueError(
            "Top and bottom filters by percent or by sum are not supported. "
            "Use a Top or Bottom filter by number of items."
        )

    # Bug-8926: whole-`Filter()`-call consumption. Consumption is tracked by the
    # SPAN of each call, not by comparing a count of calls against a count of
    # extracted predicates. The old count comparison passed whenever one call
    # produced two or more specs (`1 > 2` is False) — so two OR-joined label
    # predicates inside one call were accepted and then rendered as two clauses
    # joined by AND, silently returning too few rows. Every located call must now
    # be consumed COMPLETELY by exactly one supported translation family.
    _filter_calls = _iter_mdx_filter_calls(axis_text)
    # Bug-11537 / Bug-11515: Filter(TopCount(set, N, m), cond) ranks first and then filters
    # the N survivors, but the SQL applies the filter (WHERE/HAVING) before the
    # ORDER BY ... LIMIT, so it would rank the filtered population instead and
    # can return members the MDX excludes. Refuse it.
    if any(
        node.kind == "call" and node.name.lower() in ("topcount", "bottomcount")
        for call in _filter_calls
        for item in (call.set_nodes or ())
        for node in item.walk()
    ):
        raise ValueError(
            "Unsupported Filter() over TopCount/BottomCount on an axis. A "
            "Filter() applied to a ranked set keeps only the ranked members "
            "that pass the condition; in SQL the filter would be applied "
            "before the ranking and return members outside it. Rank the "
            "filtered set instead (TopCount(Filter(...), N, measure))."
        )
    _label_call_spans = [lf.filter_call_span for lf in applied_label_filters]
    _label_consumed = set(_label_call_spans)
    # "One exact label predicate per Filter() call" is enforced structurally, not
    # only by the anchored condition match: if any call ever yielded two
    # translations they would be AND-joined below regardless of the MDX joiner,
    # which is precisely the Bug-8926 wrong-numbers fault.
    _unconsumed = len(_label_consumed) != len(_label_call_spans)
    _measure_consumed: set[tuple[int, int]] = set()
    if filter_spec is not None and filter_spec.call_span is not None:
        # Bug-8960: the value filter consumed exactly the call it was read from.
        if filter_spec.call_span not in _label_consumed:
            _measure_consumed.add(filter_spec.call_span)
    _unconsumed = _unconsumed or any(
        call.call_span not in _label_consumed
        and call.call_span not in _measure_consumed
        for call in _filter_calls
    )
    if _unconsumed:
        raise ValueError(
            "Unsupported Filter() usage on an axis. Each Filter() call must be "
            "either a single value filter (Filter(set, [Measures].[M] op value)) "
            "or exactly ONE label filter (equality/inequality or Left/Right/InStr over "
            "[Dim].[Hier].CurrentMember.Name, with the character count equal to "
            "the compared literal's length, over a set of that same dimension). "
            "A composite condition inside one Filter() call (for example two "
            "label predicates joined by AND/OR), a condition naming a different "
            "dimension than the set being iterated, or an unrecognised Filter() "
            "call, is rejected because translating it would return incorrect "
            "(wrongly filtered) results."
        )

    # Bug-11508: ``TopCount(Filter(<set>, <cond>), N, m)`` ranks the filtered
    # set. Its Filter() must be the call a filter channel translated, so the
    # condition runs before the LIMIT; otherwise the ranking would be over the
    # unfiltered set.
    if (
        topn_spec is not None and topn_spec.filter_span is not None
        and topn_spec.filter_span not in _label_consumed
        and topn_spec.filter_span not in _measure_consumed
    ):
        raise ValueError(
            "Unsupported TopCount/BottomCount over a Filter(): the filter "
            "condition could not be translated, so the ranking would include "
            "members the filter removes."
        )
    has_any_filter = bool(filter_spec) or bool(applied_label_filters)
    has_topn = topn_spec is not None
    _check_unsupported_mdx_constructs(
        col_expr, "COLUMNS axis", allow_topn=has_topn, allow_filter=has_any_filter,
        allow_minus=bool(applied_label_filters),
    )
    _check_unsupported_mdx_constructs(
        row_expr, "ROWS axis", allow_topn=has_topn, allow_filter=has_any_filter,
        allow_minus=bool(applied_label_filters),
    )
    _check_unsupported_mdx_constructs(where_expr, "WHERE clause")
    # Bug-8721 (L18): a subselect's own WHERE is a slicer too (its members are
    # merged with the subselect filters below), held to the same rules.
    for sub_where in subselect_wheres:
        _check_unsupported_mdx_constructs(sub_where, "WHERE clause")

    # Extract measures and dimensions from all parts. The measure set is derived
    # by the SHARED ``_sql_measure_set`` helper (Bug-6887 Info measures,
    # Bug-6888 KPI constants, Bug-8751 WITH-declared calc members and their input
    # measures) so this path, the flat-LNE grain repair and the subtotal GRAIN
    # queries cannot drift apart.
    all_text = col_expr + " " + row_expr + " " + where_expr
    mdx_measures = _sql_measure_set(
        cleaned, all_text, constant_measure_names=constant_measure_names,
    )
    mdx_dims = _mdx_extract_dimensions(
        col_expr + " " + row_expr,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    # Each translation may add its own completed axis selection or lift a
    # relative coordinate. Keep the statement's shared report scope intact.
    where_filters = {name: list(values) for name, values in report_filters[0].items()}

    # Bug-5548: an enumerated member set on ROWS/COLUMNS must restrict the level
    # to exactly those members. The axis dimension is already GROUP-BY'd by
    # _mdx_extract_dimensions; merge the explicit members in as a WHERE filter so
    # the level is no longer fully expanded. A bare .Members/.Children/
    # .AllMembers expansion produces no filter (full level preserved).
    axis_member_filters = _mdx_extract_axis_member_filters(
        col_expr + " " + row_expr,
        dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
        calc_members=calc_members,
    )
    _merge_mdx_member_filter_scope(
        where_filters, axis_member_filters, context="axis/slicer filters",
    )

    if calculation_dimensions is not None:
        mdx_dims = list(calculation_dimensions)
    if calculation_coordinates:
        where_filters = _replace_member_filter_coordinates(where_filters, set(calculation_coordinates))
        _merge_mdx_member_filter_scope(where_filters, calculation_coordinates, context="calculation coordinates")

    # Bug-10759: relative calculated members need the full declared hierarchy
    # sequence to find PrevMember/NextMember/Lag/Lead. If a member predicate
    # narrows that hierarchy first, the predecessor may be absent from the
    # governed result rows and evaluating against the remaining rows gives a
    # plausible but incorrect value. Refuse that subset instead of guessing a
    # predecessor or issuing an extra query outside the existing owner path.
    relative_target_dimensions: set[str] = set()
    from src.dax.mdx_calc_members import _extract_running_total_dim, _sequence_hierarchy_dims, peer_hierarchy
    relative_calcs = [(calc, hierarchy) for calc in calc_members or [] if (hierarchy := peer_hierarchy(calc))]
    relative_hierarchies = [hierarchy for _calc, hierarchy in relative_calcs]
    relative_names = ", ".join(calc.name for calc, _hierarchy in relative_calcs)
    for calc in calc_members or []:
        if calc.calc_type not in ("running_total", "rank_asc", "rank_desc"):
            continue
        target = _extract_running_total_dim(
            calc.expression, mdx_dims, _calc_hierarchy_level_dims(dimensions_meta, hierarchy_meta),
        )
        if target is not None:
            relative_target_dimensions.update(name.casefold() for name in (
                _sequence_hierarchy_dims(calc.expression, _calc_hierarchy_level_dims(dimensions_meta, hierarchy_meta)) or [target]
            ))
    for calc in calc_members or []:
        if getattr(calc, "calc_type", None) != "index":
            continue
        target = _resolve_hierarchy_dimension_name(
            dim_name=calc.index_dimension, hierarchy_name=calc.index_hierarchy,
            level_name=calc.index_level or None, dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if target is None:
            raise ValueError("Index denominator does not resolve to a declared model level.")
        target_dims = set(hierarchy_level_dim_map.get(calc.index_hierarchy.casefold(), {}).values()) | {target}
        relative_target_dimensions.update(name.casefold() for name in target_dims)
        if relative_context_mode == "peers":
            # Descendants replaces its hierarchy coordinate while preserving
            # every independent pivot coordinate and the authored subcube.
            mdx_dims = [name for name in mdx_dims if name not in target_dims]
            mdx_dims.append(target)
    for calc in calc_members or []:
        hierarchy = str(getattr(calc, "ref_offset_dim", "") or "").strip()
        if not hierarchy or getattr(calc, "ref_offset", 0) == 0:
            continue

        target_dimension = _resolve_hierarchy_dimension_name(
            dim_name=hierarchy,
            hierarchy_name=hierarchy,
            level_name=None,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        target_dimensions = {
            name.casefold()
            for name in dim_names
            if target_dimension and name.casefold() == target_dimension.casefold()
        }
        declared_levels = hierarchy_level_dim_map.get(hierarchy.casefold(), {})
        target_dimensions.update(
            level_dimension.casefold()
            for level_dimension in declared_levels.values()
            if level_dimension in dim_names
        )
        if not target_dimensions:
            raise ValueError(
                "A relative calculated member references a hierarchy that is "
                "not declared in the model, so its navigation order cannot be resolved."
            )
        relative_target_dimensions.update(target_dimensions)
        if relative_context_mode in {"display","peers"}:
            continue
        # Bug-10870: Execute never reaches the four refusals below. It always
        # translates a relative member in "display" and "peers" mode and
        # answers these layouts from the complete peers (guarded by
        # test_execute_always_gives_a_relative_member_its_context_mode). They
        # only protect a direct translation that supplies no member context.
        if topn_spec is not None:
            raise ValueError(
                "A relative calculated member cannot be evaluated with "
                "TopCount/BottomCount because ranking may remove the previous "
                "or next member needed for navigation."
            )
        if filter_spec is not None:
            raise ValueError(
                "A relative calculated member cannot be evaluated with a "
                "measure Filter because it may remove the previous or next "
                "member needed for navigation."
            )
        if target_dimensions & {
            lf.dim_ref.casefold() for lf in applied_label_filters
        }:
            raise ValueError(
                "A relative calculated member cannot be evaluated with a "
                "label Filter on its hierarchy because it may remove the "
                "previous or next member needed for navigation."
            )
        if target_dimensions & {
            name.casefold() for name in _member_filter_dimensions(where_filters)
        }:
            raise ValueError(
                "A relative calculated member cannot be evaluated over an "
                "explicitly filtered member subset of its hierarchy because "
                "the required previous or next member may be missing."
            )

    # Bug-1060: every WHERE-slicer dimension member must have resolved AND
    # produced a filter. Reject anything that would otherwise run unfiltered.
    for slicer_text in [where_expr, *subselect_wheres]:
        _assert_where_members_applied(
            slicer_text, where_filters, dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
    # Bug-5548 (Codex review): the AXIS enumerated-set path must fail loud too.
    # An unknown or partially-resolving member set on ROWS/COLUMNS would
    # otherwise be silently dropped (above, in the merge) and the level run
    # unfiltered — the same fail-open seam as Bug-1060. Level expansions
    # (.Members/.Children/.AllMembers) and (All) are exempt.
    #
    # Bug-8925: the audit also receives the occurrence-bound evidence of what the
    # label-filter channel consumed — spans, never dimension names — so a
    # reference that provably produced a rendered LIKE predicate is exempt and
    # every other reference stays subject to rejection. The SAME `axis_text`
    # object the spans were measured on is passed here.
    for _axis_expression in (col_expr, row_expr):
        assert_no_axis_navigation(_axis_expression)
    _assert_axis_member_references_applied(
        axis_text, where_filters, dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
        translated_label_filters=applied_label_filters,
        calc_members=calc_members,
    )
    # Finding XMLA-LF-B1: consumption was proven per Filter() CALL; this proves the whole
    # axis EXPRESSION. Two calls that each translate cleanly still return the
    # wrong rows when the axis combines them with Union() (or any other
    # non-conjunctive set construct), because every rendered clause is appended
    # to one globally AND-joined list below. Runs after the member audit so the
    # existing, more specific member diagnostics are still what a user sees when
    # they also apply.
    _assert_label_filters_not_set_combined(axis_text, applied_label_filters)
    # The check above names the label filter in its message, so it goes first.
    if applied_label_filters:
        for _label, _axis_expression in (("COLUMNS", col_expr), ("ROWS", row_expr)):
            _check_unsupported_mdx_constructs(
                _axis_expression, f"{_label} axis", allow_topn=has_topn, allow_filter=has_any_filter,
            )

    # When subtotals are detected, expand dimensions to include all
    # hierarchy levels so the detail query returns the grain columns
    # needed for parent assignment and hierarchical sorting.
    # Bug-11663: a leaf-only hierarchy serves just its named level; the
    # ancestor columns it adds are member identity, not result grain.
    identity_only_dims: set[str] = set()

    def include_hierarchy_path(path):
        # Native source ordering must compare ancestors before their children.
        # Keep each path at its axis position; independent paths stay separate.
        at = min((mdx_dims.index(dim) for dim in path if dim in mdx_dims), default=len(mdx_dims))
        mdx_dims[:] = [dim for dim in mdx_dims if dim not in path]
        mdx_dims[at:at] = path

    if subtotal_hierarchies:
        dim_set = set(mdx_dims)
        for sh in subtotal_hierarchies:
            path = [level.dim_name for level in sh.levels if level.dim_name in dim_names]
            if sh.leaf_only:
                identity_only_dims.update(set(path) - dim_set)
            include_hierarchy_path(path)
            dim_set.update(path)

    if topn_spec and relative_context_mode != "peers" and _topn_has_breakdown(
        topn_spec, axis_text, [dim for dim in mdx_dims if dim not in identity_only_dims],
        dict(dim_names=dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
             hierarchy_default_dim_map=hierarchy_default_dim_map),
    ):
        raise ValueError(
            "TopCount/BottomCount must be evaluated at its member set's grain before "
            "adding a breakdown. This axis shape cannot rank the set independently."
        )

    if filter_spec is not None and filter_spec.call_span is not None:
        _matched_call = next(
            (c for c in _filter_calls if c.call_span == filter_spec.call_span),
            None,
        )
        if _matched_call is not None and _matched_call.set_text is not None:
            filter_dims = _mdx_extract_dimensions(
                _matched_call.set_text,
                dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            if set(filter_dims) != set(mdx_dims) - identity_only_dims:
                raise ValueError(
                    "Unsupported nested value Filter() on an axis: the filtered set's "
                    "grain differs from the query's result grain, so evaluating the "
                    "value filter as a single HAVING clause would test detail cells "
                    "instead of the filtered set's members."
                )

    # Plain multi-level CrossJoin coordinates retain their declared ancestors
    # too. Equal leaf keys under different parents must not collapse in SQL
    # before the canonical member/cell owner receives their complete paths.
    for path in _plain_crossjoin_level_paths(parsed_statement, dimensions_meta, hierarchy_meta):
        include_hierarchy_path([dimension for dimension in path if dimension in dim_names])

    # Bug-10965: a statement that names no measure is answered without one.
    # With no grouping either there is nothing to ask the model for: the
    # statement's own members (an All member, a calculated member over
    # constants) form the answer and every cell is empty. No measure is ever
    # chosen on the user's behalf.
    mathematical_members = _routed_mathematical_members(cleaned, calc_members or [])
    if not mdx_measures and not mdx_dims and not mathematical_members:
        return "", "jdbc"

    # A measure whose aggregation token is ``last_non_empty`` with no balance
    # (semi-additive) behaviour is a legacy shape the model service no longer
    # saves. Balances are calculated by the query router from the measure's
    # semi-additive behaviour; refuse rather than guess.
    legacy_balance_measures = _lne_measures_for_mdx(
        mdx_measures, measures_meta, measure_canonical,
    )
    if legacy_balance_measures:
        raise ValueError(
            "Measure(s) " + ", ".join(sorted(legacy_balance_measures)) + " use "
            "the aggregation 'last_non_empty' without a balance behaviour, "
            "which is no longer supported. Ask the model's author to set the "
            "measure's semi-additive behaviour (for example 'last non-empty') "
            "and deploy the model."
        )

    select_parts: list[str] = []
    for dim in mdx_dims:
        select_parts.append(_q(dim))
    unresolved_measures: list[str] = []
    for meas in mdx_measures:
        canonical = measure_canonical.get(meas.lower())
        if not canonical:
            # Bug-11708 (constitution 1.8, 2.18): a name this cube's metadata
            # does not carry is forwarded unchanged as a bare measure; the
            # model service decides (an explicitly hidden field, a field
            # outside the persona and an unknown name are refused there).
            unresolved_measures.append(meas)
            select_parts.append(_q(meas))
            continue
        if canonical.lower() in undefined_measures:
            continue
        qc = _q(canonical)
        agg = measure_agg.get(canonical, "SUM")
        if agg == SEMI_ADDITIVE_AGG:
            # Bug-10617: bare, so the router applies the period rule here.
            measure_expression = qc
        else:
            measure_expression = aggregate_sql(agg, qc)
        select_parts.append(f'{measure_expression} AS {qc}' if agg != SEMI_ADDITIVE_AGG else qc)

    mathematical_context_only = mathematical_members and not select_parts
    if mathematical_members:
        for calc in mathematical_members:
            if calc.name.casefold() in measure_canonical or calc.name.casefold() in {name.casefold() for name in mdx_dims}:
                raise ValueError("A mathematical calculated member must have its own output name.")
        if not select_parts:
            select_parts.append('1 AS "mdx_context"')

    # A set ranked or filtered by a measure that has no value here has no
    # members to rank or keep; that is the user's question, so say why.
    for _spec_measure in (
        [cond.measure for cond in filter_spec.conditions] if filter_spec else []
    ) + ([topn_spec.measure] if topn_spec else []):
        _spec_name = measure_canonical.get(_spec_measure.lower(), _spec_measure).lower()
        if _spec_name in empty_cell_measures:
            raise ValueError(
                f"The measure {_spec_measure} has no value at the level of "
                "detail this report shows, so it cannot rank or filter here. "
                "Show the level the measure compares by (for example the "
                "month for a prior-month figure), or a level below it."
            )
        if _spec_name in undefined_measures:
            raise ValueError(
                f"The measure {_spec_measure} has no value without a period "
                "of its date in the report, so it cannot rank or filter here. "
                "Add a period (for example the year) to the report."
            )
    if undefined_measures and refuse_displayed_undefined:
        displayed = [
            measure_canonical.get(name.lower(), name)
            for name in _displayed_model_measures(
                cleaned, all_text, constant_measure_names=constant_measure_names,
            )
            if measure_canonical.get(name.lower(), name).lower()
            in undefined_measures - empty_cell_measures
        ]
        if displayed:
            raise DisplayedMeasureUndefined(displayed)
    if not select_parts:
        if undefined_measures:
            return "", "jdbc"
        # Bug-10554: the router reads SQL only; a statement whose fields are
        # none of the model's is refused here, never forwarded as raw text.
        raise ValueError(
            "This statement names no field of the model: "
            + ", ".join(sorted(str(dim) for dim in mdx_dims))
        )

    from_table = _q(model_slug or "model_table")
    context_filters = (_replace_member_filter_coordinates(where_filters, relative_target_dimensions)
                       if relative_context_mode == "peers" else where_filters)
    if relative_context_mode == "peers":
        # The subcube is the declared calculation population. Only display
        # selection and the replaced relative coordinate are lifted from peers.
        _merge_mdx_member_filter_scope(context_filters, _slicer_beside_hierarchies(
            where_expr, relative_hierarchies, relative_target_dimensions, relative_names,
            lambda text: _replace_member_filter_coordinates(_mdx_extract_where_filters(
                text, dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            ), set(calculation_coordinates or ())),
        ), context="relative peer slicer")
        _merge_mdx_member_filter_scope(context_filters,subselect_filters,
                                       context="relative peer subcube filters")
    where_sql_clauses = _build_where_sql_clauses(
        context_filters, _q,
        dim_type_map=_dim_type_map_from_meta(dimensions_meta),
    )
    # Bug-8925: the SAME rendered clause that earned the audit exemption is what
    # reaches the SQL. The exemption is therefore a proof, not an assertion:
    # this exact reference already produced this exact predicate.
    for lf in applied_label_filters:
        if relative_context_mode != "peers" or lf.dim_ref.casefold() not in relative_target_dimensions:
            where_sql_clauses.append(lf.sql_clause)
    sql = f'SELECT {", ".join(select_parts)} FROM {from_table}'
    if where_sql_clauses:
        sql += f" WHERE {' AND '.join(where_sql_clauses)}"
    group_cols = [_q(d) for d in mdx_dims] if mdx_dims else []
    if group_cols:
        sql += f' GROUP BY {", ".join(group_cols)}'
    elif unresolved_measures or (mathematical_members and not mdx_measures) or any(
        measure_agg.get(measure_canonical.get(m.lower(), m)) == SEMI_ADDITIVE_AGG
        for m in mdx_measures
    ):
        # Bug-10617/10625: a bare semi-additive measure with no grouping is
        # the grand total; ``GROUP BY ()`` asks the router for one row. A
        # forwarded bare measure (Bug-11708) is asked the same way, so the
        # router reads it as a measure at its own aggregation (Bug-9740).
        sql += " GROUP BY ()"
    if filter_spec and relative_context_mode != "peers":
        # The MDX `Filter(set, [Measures].[m] op value ...)` tests *aggregated*
        # measures per member, so every predicate belongs in HAVING over the
        # GROUP BY entity AND must wrap its measure in the measure's aggregate.
        # A bare column reference (`HAVING "m" op value`) is rejected by
        # PostgreSQL (column neither grouped nor aggregated) and mis-resolves on
        # other engines, so each clause mirrors the SELECT-list aggregate and
        # the model-service preview's `_build_filter_having`. All conditions and
        # the compiler's single AND/OR joiner are rendered so the gateway result
        # never silently contradicts the deployed named set.
        having_clauses: list[str] = []
        for cond in filter_spec.conditions:
            canon = measure_canonical.get(cond.measure.lower(), cond.measure)
            agg_expr = _group_value_sql(canon, measure_agg.get(canon, "SUM"))
            # Bug-5523: a `CoalesceEmpty([m], d)` operand replaced an empty/null
            # measure cell with `d` in MDX BEFORE the comparison, so a group whose
            # aggregate is NULL/empty is tested as `d op value` and may be
            # INCLUDED. Plain `AGG(m) op value` yields NULL (unknown -> excluded)
            # for those groups, dropping rows MDX keeps. Wrapping the aggregate in
            # `COALESCE(AGG(m), d)` reproduces the MDX semantics exactly for every
            # operator (`= 0`, `<= 0`, `> 5`, ...). COALESCE is ANSI SQL; the
            # router transpiles to the source dialect downstream.
            if cond.coalesce_default is not None:
                agg_expr = f"COALESCE({agg_expr}, {cond.coalesce_default})"
            having_clauses.append(f"{agg_expr} {cond.operator} {cond.value}")
        joiner = f" {filter_spec.logic} "
        sql += f' HAVING {joiner.join(having_clauses)}'
    if topn_spec and relative_context_mode != "peers":
        canon = measure_canonical.get(topn_spec.measure.lower(), topn_spec.measure)
        # Analysis Services ranks an empty value as zero (MDX comparison
        # rule). The sort key says exactly that; SQL alone would put NULL
        # first in a descending sort. The key is the group value, as in
        # HAVING: inside COALESCE a bare name is the input column, not the
        # output, once the router runs the statement as written.
        direction = "DESC" if topn_spec.descending else "ASC"
        rank_value = _group_value_sql(canon, measure_agg.get(canon, "SUM"))
        order = [f"COALESCE({rank_value}, 0) {direction}", *(_q(dim) for dim in mdx_dims)]
        sql += f' ORDER BY {", ".join(order)} LIMIT {topn_spec.count}'
    elif mdx_dims:
        # Bug-6655, Bug-19643: MDX lists members in key order, a grouped source
        # result has none. A list on an axis keeps its own order: the axis
        # renderer ranks its members, whatever order the rows arrive in.
        sql += f' ORDER BY {", ".join(_q(d) for d in mdx_dims)}'

    if mathematical_members:
        from src.dax.mdx_mathematical_sql import append_mathematical_projections

        sql = append_mathematical_projections(sql, mathematical_members, empty_measures=undefined_measures,
                                             hidden_columns=("mdx_context",) if mathematical_context_only else ())
    return sql, "jdbc"




def _extract_axis_hierarchy_dimension_aliases(
    mdx: str,
    *,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> dict[str, str]:
    """
    Map axis hierarchy names used in MDX to semantic dimension names selected in SQL.
    """
    from src.dax.subtotal_engine import strip_all_level_sets

    # Bug-19669: a hierarchy whose set is its All member alone selects no
    # column; with an alias it would take over the column of another field.
    expr = " ".join(strip_all_level_sets(_mdx_axis_expr(mdx, axis)) for axis in (0, 1))
    aliases: dict[str, str] = {}

    refs = [
        reference.node
        for reference in expression_references(
            expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
        if reference.node.kind == "ref"
    ]
    expansions = {"members", "allmembers"}

    # This first pass deliberately wins when a hierarchy has multiple level
    # dimensions: preserve the exact-level alias before the default hierarchy
    # alias in the second pass.
    for node in refs:
        segs = node.segments
        index = 0
        while index < len(segs):
            if not _name_chain(segs, index, 3):
                index += 1
                continue
            hierarchy_alias = segs[index].text.strip()
            resolved = _resolve_hierarchy_dimension_name(
                dim_name=hierarchy_alias,
                hierarchy_name=segs[index + 1].text.strip(),
                level_name=segs[index + 2].text.strip(),
                dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            if resolved and resolved in dim_names:
                aliases.setdefault(hierarchy_alias, resolved)
            end = index + 3
            if (
                end < len(segs)
                and segs[end].dotted
                and segs[end].kind in ("key", "name")
            ):
                end += 1
            if (
                end < len(segs)
                and segs[end].kind == "ident"
                and segs[end].dotted
                and segs[end].text.casefold() in expansions
            ):
                end += 1
            index = max(index + 1, end)

    for node in refs:
        segs = node.segments
        index = 0
        while index < len(segs):
            if not _name_chain(segs, index, 2):
                index += 1
                continue
            hierarchy_alias = segs[index].text.strip()
            resolved = _resolve_hierarchy_dimension_name(
                dim_name=hierarchy_alias,
                hierarchy_name=segs[index + 1].text.strip(),
                level_name=None,
                dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            if resolved and resolved in dim_names:
                aliases.setdefault(hierarchy_alias, resolved)
            end = index + 2
            if (
                end < len(segs)
                and segs[end].dotted
                and segs[end].kind == "name"
            ):
                end += 1
            if (
                end < len(segs)
                and segs[end].kind == "ident"
                and segs[end].dotted
                and segs[end].text.casefold() in expansions
            ):
                end += 1
            index = max(index + 1, end)

    return aliases


def _alias_result_dimensions_for_hierarchy_axes(
    *,
    columns: list[str],
    rows: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    alias_to_source: dict[str, str],
    caption_columns: dict[str, str] | None = None,
    measures_meta: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """
    Rename SQL result dimension columns to hierarchy aliases expected by axis rendering.

    ``caption_columns`` is the router-declared ``{key: caption column}`` map
    (Bug-10652); only a declared caption follows its key's aliases. Return the
    allocated mapping with the renamed columns so consumers never infer roles
    from a suffix, including when a measure occupies the preferred label.
    """
    declared_captions = dict(caption_columns or {})
    if not alias_to_source:
        return columns, rows, dimensions_meta, declared_captions

    source_to_aliases: dict[str, list[str]] = {}
    for alias, source in alias_to_source.items():
        if source not in columns or alias in columns:
            continue
        source_to_aliases.setdefault(source, []).append(alias)

    if not source_to_aliases:
        return columns, rows, dimensions_meta, declared_captions

    from src.dax.mdx_execute import _member_caption_col

    taken = {
        str(name).casefold()
        for name in [*columns, *alias_to_source, *(m.get("name") for m in measures_meta or [])]
        if name
    }
    caption_to_aliases: dict[str, list[str]] = {}
    for source, aliases in source_to_aliases.items():
        companion = declared_captions.get(source)
        if companion not in columns:
            continue
        for alias in aliases:
            base = _member_caption_col(alias)
            allocated = base
            suffix = 1
            while allocated.casefold() in taken:
                suffix += 1
                allocated = f"{base}_{suffix}"
            taken.add(allocated.casefold())
            caption_to_aliases.setdefault(companion, []).append(allocated)
            declared_captions[alias] = allocated
    new_columns: list[str] = []
    for col in columns:
        aliases = source_to_aliases.get(col) or caption_to_aliases.get(col)
        if aliases:
            new_columns.extend(aliases)
        else:
            new_columns.append(col)

    new_rows: list[dict[str, Any]] = []
    for row in rows:
        out = dict(row)
        for source, aliases in source_to_aliases.items():
            if source in row:
                for alias in aliases:
                    out[alias] = row[source]
        for source, aliases in caption_to_aliases.items():
            if source in row:
                for alias in aliases:
                    out[alias] = row[source]
        new_rows.append(out)

    out_dimensions = list(dimensions_meta)
    existing_names = {str(d.get("name") or "") for d in out_dimensions}
    for alias in new_columns:
        source = alias_to_source.get(alias)
        if not source or alias in existing_names:
            continue
        out_dimensions.append({"name": alias})
        existing_names.add(alias)

    return new_columns, new_rows, out_dimensions, declared_captions


# ---------------------------------------------------------------------------
# Named-set inlining (Bug-5499)
# ---------------------------------------------------------------------------

def _mdx_references_named_set(mdx: str, name: str) -> bool:
    """Test whether the saved-set inliner can substitute this name."""
    if not mdx or not name:
        return False
    try:
        references = statement_references(mdx)
    except MDXParserUnavailableError:
        return False
    target = name.strip().lower()
    return any(named_set_reference_name(reference) == target for reference in references)


_CALCULATED_SET_TYPES = frozenset({"topN", "filter", "sql_query"})


def _router_error_fault(exc: QueryRouterError) -> Response:
    """The XMLA answer to a query-router refusal.

    Wave C #5: a 403 from the query-router execute path is an ACCESS DENIAL
    (persona / CLS / RLS), including a query that references a CLS-blocked
    column. Surface it as an XMLA access-denied SOAP CLIENT fault, not a
    generic Server fault — the uniform CLS contract across surfaces (REST
    403 / JDBC 42501 / XMLA access-denied). Never a partial/redacted result.
    """
    if exc.status_code == 401:
        return _downstream_authentication_fault()
    if exc.status_code == 403:
        return _soap_fault(scrub_url_from_text(exc.detail), "Client", status_code=403)
    logger.error("Governed XMLA query failed: %s", exc)
    return _soap_fault(scrub_url_from_text(exc.detail), "Server")


async def _resolve_named_set_report_filters(
    mdx: str, named_sets: list[dict[str, Any]], evaluator_factory, non_empty_factory,
    member_levels_for, execute_members, values_of: ValuesOf | None, *, filter_axes: bool = False,
) -> str:
    """Resolve named report selections before a saved query chooses its winners.

    Each selection uses the existing governed set evaluator in its cube
    context, just as a set-valued slicer does. Resolve inner subselects first
    so evaluating a selection never includes that selection in its own cube.
    The report's display axes are left for the saved-query relay below.
    """
    if not any((ns.get("builder_definition") or {}).get("saved_query") for ns in named_sets):
        return mdx
    # Native Excel value filters also choose the report population. Resolve
    # them while their subselect context is intact, before saved-set ranking
    # or the recursive selection reduction removes their enclosing statement.
    if has_value_filter_sets(mdx):
        mdx = await resolve_value_filter_sets(mdx, evaluator_factory, _ranked_parent_budget.get(), values_of)
    parsed = parse_mdx_statement(mdx)
    if parsed.subselect is not None:
        inner = parsed.subselect.raw_mdx.strip()[1:-1]
        inner = await _resolve_named_set_report_filters(
            inner, named_sets, evaluator_factory, non_empty_factory,
            member_levels_for, execute_members, values_of, filter_axes=True,
        )
        start, end = parsed.from_clause_span
        mdx = mdx[:start] + f"FROM ({inner})" + mdx[end:]
        parsed = parse_mdx_statement(mdx)
    # Keep declarations that the report's WHERE uses, without evaluating its
    # display-axis sets outside that WHERE. The existing reducers resolve
    # statement sets and Excel's AGGREGATE slicer before ranking as well.
    prefix = mdx[:parsed.select_statement_span[0]]
    scope = mdx if filter_axes else prefix + "SELECT {} ON 0 " + _set_eval_from_clause(mdx)
    context = _cube_context_statement(scope)
    if has_statement_sets(scope):
        flat_levels, hierarchy_levels = await member_levels_for(scope)
        set_context = prefix + context
        scope = await resolve_statement_sets(
            scope, evaluator_factory(set_context), non_empty_factory(set_context),
            flat_levels=flat_levels,
            member_paths=MemberCanonicalizer(
                scope, hierarchy_levels, execute_members, flat_levels=flat_levels,
            ),
        )
    reduced_members: list[str] = []
    if has_set_valued_slicer(scope):
        declared = declared_members(scope)
        scope = await reduce_set_slicers(scope, evaluator_factory(context))
        remaining = declared_members(scope)
        reduced_members = [name for name in declared if name not in remaining]
    selections = [
        ns for ns in named_sets
        if _mdx_references_named_set(scope, ns.get("name", ""))
    ]
    evaluate = evaluator_factory(context)
    resolved = []
    for ns in selections:
        name = ns["name"].replace("]", "]]")
        members = await evaluate(f"[{name}]", False)
        # Parenthesise the set so a bare WHERE [Set] remains a legal slicer.
        resolved.append({**ns, "expression": "({" + ", ".join(members) + "})"})
    scope = _inline_named_sets(scope, resolved)
    if filter_axes:
        return scope
    start, end = parsed.from_where_span
    # The slicer members reduced in the scope are gone from the new WHERE; drop
    # their declarations as well, or they reach the calculations unreferenced.
    return drop_member_declarations(
        mdx[:start] + _set_eval_from_clause(scope) + mdx[end:], reduced_members,
    )


async def _calculated_sets_from_router(
    mdx: str,
    named_sets: list[dict[str, Any]],
    *,
    model_id: str,
    model_slug: str,
    tenant_slug: str,
    jwt_token: str,
    persona_id: str | None,
    include_hidden: bool,
    resolve_dimensions: Callable[[set[str]], Awaitable[list[dict[str, Any]]]],
    model_filters: list[str],
    execute: Callable[..., Any],
    hierarchy_names: Collection[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Members of the calculated sets this statement uses, from the router.

    A calculated set (top N, filtered, free-hand SQL) is a saved query. The
    gateway relays it to the query router with the report's own slicer and
    subselect filters added, under the caller's persona, and places the members
    the router returns instead of the set's formula. The caller's ordinary
    executor retains the bound private-cube context and parameters. Matching,
    binding and security stay with the router. A hand-written set, or a set
    without a saved query, keeps its formula.
    """
    import sqlglot
    from shared.named_list_compiler import _quote_member
    from shared.typed_member_ref import decode_member_source_value, encode_member_key_token
    from src.dax.member_uname import first_bracket_body

    used = [
        ns for ns in named_sets
        if (ns.get("builder_definition") or {}).get("type") in _CALCULATED_SET_TYPES
        and (ns.get("builder_definition") or {}).get("saved_query")
        and ns.get("bind_dimension")
        and _mdx_references_named_set(mdx, ns.get("name", ""))
    ]
    if not used:
        return named_sets
    # The statement names the sets here. Their bound dimensions only appear
    # in the statement after these returned members have been encoded.
    dimensions_meta = await resolve_dimensions({ns["bind_dimension"].casefold() for ns in used})
    dim_types = {name.casefold(): kind for name, kind in _dim_type_map_from_meta(dimensions_meta).items()}
    flat_dimensions = {d["name"].casefold(): d for d in dimensions_meta if d.get("name")}
    resolved: dict[str, str] = {}
    ranked: set[str] = set()
    for ns in used:
        # Bug-11585: the saved query names the model by its name when saved; a
        # cloned, imported or renamed model runs it under its current name.
        query = sqlglot.parse_one(
            saved_query_over_model(
                ns["builder_definition"]["saved_query"], model_slug,
                model_filters=model_filters,
            ),
            read="postgres",
        )
        if query.args.get("order"):
            ranked.add(ns["name"])
        result = await execute(
            model_id=model_id, sql=query.sql(dialect="postgres"),
            tenant_slug=tenant_slug, jwt_token=jwt_token,
            include_hidden=include_hidden, persona_id=persona_id,
        )
        rows = result.get("rows") or []
        settings = _get_settings()
        try:
            require_complete_list_result(
                rows, query=query, builder_type=ns["builder_definition"]["type"],
                member_cap=min(settings.NAMED_LIST_MEMBER_CAP, settings.NAMED_LIST_MEMBER_CAP_CEILING),
                truncated=bool(result.get("truncated")),
            )
        except ValueError as exc:
            raise QueryRouterError(f"Named set '{ns['name']}' {exc}", 400) from exc
        dim = str(ns["bind_dimension"])
        dim_type = dim_types.get(dim.casefold())
        owner = dim
        if dim.casefold() in hierarchy_names and (field := flat_dimensions.get(dim.casefold())):
            # The saved query binds the flat column. Qualify its members so
            # the older [Name].[Name] hierarchy spelling cannot claim them.
            owner = first_bracket_body(dimension_unique_name_for(field)) or dim
        members = []
        for row in rows:
            if not isinstance(row, dict) or not row:
                continue
            value = next(iter(row.values()))
            key = decode_member_source_value(value, dim_type)
            members.append(_quote_member(owner, dim, encode_member_key_token(key)))
        resolved[ns["name"]] = "{" + ", ".join(members) + "}"
    return [
        {**ns, "expression": resolved[ns["name"]], "keeps_order": ns["name"] in ranked}
        if ns.get("name") in resolved else ns
        for ns in named_sets
    ]


def _keep_ranked_set_order(mdx: str, named_sets: list[dict[str, Any]]) -> str:
    """Remove Excel's ordering wrapper around a set the router ranked.

    Excel places a set as ``Hierarchize([Set])`` or
    ``Hierarchize(Distinct([Set]))``, with or without braces around the
    reference, which would put its members in
    hierarchy order. A set whose saved query orders its rows (a Top N list)
    keeps that order (owner decision 2026-10-14: a top N is ordered by rank).
    The members are already distinct, so only the order changes; a literal set
    keeps its written order on the axis.
    """
    for ns in named_sets:
        if not ns.get("keeps_order"):
            continue
        name = re.escape(str(ns.get("name", "")).replace("]", "]]"))
        reference = rf"(?:\{{\s*(?P<braced>\[{name}\])\s*\}}|(?P<bare>\[{name}\]))"
        for pattern in (
            rf"Hierarchize\s*\(\s*Distinct\s*\(\s*{reference}\s*\)\s*\)",
            rf"Hierarchize\s*\(\s*{reference}\s*\)",
        ):
            try:
                spans = {
                    (ref.node.start, ref.node.end): ref
                    for ref in statement_references(mdx) if not ref.declared
                }
            except MDXParserUnavailableError:
                # Execute's parser admission reports this; do not guess which
                # apparent references in raw text are real set references.
                return mdx

            def unwrap(match: re.Match) -> str:
                reference = spans.get(match.span("braced")) or spans.get(match.span("bare"))
                if reference is None:
                    return match.group(0)
                return encode_for_reference("{[" + str(ns["name"]).replace("]", "]]") + "]}", reference)

            mdx = re.sub(pattern, unwrap, mdx, flags=re.IGNORECASE)
    return mdx


def _inline_named_sets(
    mdx: str,
    named_sets: list[dict[str, Any]],
    *, measure_addresses: dict[str, str] | None = None,
) -> str:
    """Replace named-set references in MDX with their compiled expressions.

    When a BI tool (Excel / Power BI) places a saved named set on an axis, it
    emits the set NAME as a bare reference:

      ``SELECT {[Measures].[Revenue]} ON COLUMNS, {[Top Customers]} ON ROWS ...``

    or without braces:

      ``SELECT {[Measures].[Revenue]} ON COLUMNS, [Top Customers] ON ROWS ...``

    The gateway's axis/dimension extractors do not recognise the bare set name
    (it is not a ``[Dim].[Hier]`` bracket or a ``[Measures].[m]`` reference), so
    no dimensions are detected on the axis and the row axis renders empty.

    This function replaces every named-set reference with the set's stored MDX
    expression (e.g. ``TopCount([customer].[customer].Members, 5, [Measures].[Revenue])``).
    The replacement makes the expression visible to the existing axis/dimension
    extractors and the SQL translator.

    Replacement targets are parsed name references, matched case-insensitively:
      - ``[SetName]`` — bracket-quoted bare name
      - ``SetName``   — bare identifier (only when it is not an MDX keyword)

    Sets whose expression is empty or whitespace-only are skipped.
    Sets with ``list_type == "sql_fixed"`` are unconditionally skipped (Invariant 8).

    Bug-8713: substitution is iterated to a FIXED POINT. One ordered pass
    resolved a set that references another set only when the parent happened to
    be substituted before the child — i.e. correctness depended on the order the
    model-service returned the rows in. In the other order the parent's
    expression introduced a bare ``[Child]`` token after the child's turn had
    already passed; the axis extractors do not recognise a bare set name, so the
    axis rendered EMPTY rather than failing. Iterating removes the order
    dependence, and the depth cap makes a cyclic definition fail LOUD instead of
    spinning or silently emitting an unresolved token.
    """
    if not named_sets or not mdx:
        return mdx

    result = mdx
    for _pass in range(_NAMED_SET_MAX_EXPANSION_DEPTH):
        expanded = _inline_named_sets_once(result, named_sets, measure_addresses)
        if expanded == result:
            break
        result = expanded
    else:
        # The last bounded pass may have produced the final acyclic expansion.
        # Probe one equality pass before classifying the chain as cyclic; this
        # keeps the documented depth cap while allowing exactly ten nested
        # definitions to settle (Bug-8713 / L1-R1-007).
        final = _inline_named_sets_once(result, named_sets, measure_addresses)
        if final == result:
            return result
        raise ValueError(
            "Named set expansion did not settle after "
            f"{_NAMED_SET_MAX_EXPANSION_DEPTH} passes; a named set most likely "
            "references itself (directly or through another set). Break the "
            "cycle in the set definitions."
        )
    return result


# Nesting deeper than this is a definition cycle in practice, not a real model.
# The cap is what turns a cycle into a loud error instead of an unbounded loop.
_NAMED_SET_MAX_EXPANSION_DEPTH = 10


def _inline_named_sets_once(
    mdx: str,
    named_sets: list[dict[str, Any]],
    measure_addresses: dict[str, str] | None,
) -> str:
    """One ordered substitution pass — see ``_inline_named_sets``."""
    result = mdx
    for ns in named_sets:
        # Skip SQL-type named lists — they must never be inlined as MDX.
        # Invariant 8 (architecture_tessallite-named-lists.md): an SQL list
        # must never be pasted into MDX.  A NULL/empty expression would be
        # harmlessly skipped by the empty-expression check below, but a
        # sql_fixed set that somehow carries a non-empty expression would be
        # wrongly inlined as MDX (silent wrong results).  list_type is the
        # authoritative discriminator, not the expression value.
        if ns.get("list_type") == "sql_fixed":
            continue

        name = ns.get("name", "")
        expression = (ns.get("expression") or "").strip()
        if not name or not expression:
            continue

        try:
            references = statement_references(result)
        except MDXParserUnavailableError:
            # The normal Execute admission path reports this failure. Leaving
            # the input unchanged avoids guessing at replacement boundaries.
            continue

        target = name.lower()
        spans = {
            (reference.node.start, reference.node.end): reference
            for reference in references
            if named_set_reference_name(reference) == target
        }

        if spans and measure_addresses is not None:
            # Stored MDX refers to the model's measures. Encode those addresses
            # at expansion, before they can mix with saved workbook references.
            expression = rewrite_ordinary_measure_addresses(
                expression, measure_addresses, to_wire=True, stored_expression=True,
            )
        for (start, end), reference in sorted(spans.items(), reverse=True):
            # A set named inside a StrToSet string stays one string literal.
            result = result[:start] + encode_for_reference(expression, reference) + result[end:]

    return result


def _mdx_scan_statement_body_offset(mdx: str) -> int:
    """Read the SELECT offset from the structured statement parse."""
    parsed = parse_mdx_statement(mdx)
    if parsed.has_error:
        return 0
    start, end = parsed.select_statement_span
    return start if start >= 0 and end >= start else 0


# Statements larger than the shared statement cache UTF-8 byte budget bypass
# memoisation so large requests are never pinned in process memory across calls.
@functools.lru_cache(maxsize=32)
def _mdx_statement_body_offset_cached(mdx: str) -> int:
    return _mdx_scan_statement_body_offset(mdx)


def _mdx_statement_body_offset(mdx: str) -> int:
    """Offset of the statement's first top-level ``SELECT``, or 0.

    Memoised for statements within the shared UTF-8 byte budget so repeated
    lookups during one Execute reuse a single parse without retaining large
    request bodies in process memory.
    """
    if not mdx:
        return 0
    if not fits_statement_cache(mdx):
        return _mdx_scan_statement_body_offset(mdx)
    return _mdx_statement_body_offset_cached(mdx)


def _mdx_statement_body(mdx: str) -> str:
    """Return the statement from its first TOP-LEVEL ``SELECT``, dropping any
    ``WITH`` prelude.

    Bug-8750. Every axis extractor below falls back to
    ``(?:SELECT|,)\\s+(.*?)\\s+ON\\s+(?:COLUMNS|0)`` and ``re.search`` returns the
    LEFTMOST match — so a comma anywhere in a ``WITH MEMBER ... AS ...`` prelude
    (which is where Excel puts every "Show Values As" / custom-group definition)
    anchors the axis-0 capture in the middle of the WITH clause. The captured
    fragment then carries the tail of a calc-member EXPRESSION, which downstream
    reads as axis content: an enumerated member in it becomes a keep-only WHERE
    filter on the main detail SQL (silently one product instead of all), a
    ROWS-axis dimension is attributed to the COLUMNS axis (wrong % of Row/Column
    Total split), and an unfilterable reference trips the Bug-1060 fail-loud audit
    and refuses the whole Execute.

    Fixing it at each regex would leave the next extractor exposed, so the
    statement body is normalised ONCE here and every axis extractor starts from
    it. A subselect's inner ``SELECT`` (always inside ``FROM ( ... )``) and a
    ``SELECT`` inside a member caption, string literal or comment are never
    mistaken for the statement's own. Returns ``mdx`` unchanged when no top-level
    ``SELECT`` exists (a DAX statement, or a fragment already extracted) — the
    pre-fix behaviour, so an unparseable statement degrades safely.
    """
    if not mdx:
        return mdx
    cut = _mdx_statement_body_offset(mdx)
    return mdx[cut:] if cut else mdx


def _mdx_with_prelude(mdx: str) -> str:
    """Everything BEFORE the statement's top-level ``SELECT`` — i.e. the ``WITH``
    formula list, or ``""`` when the statement has none."""
    if not mdx:
        return ""
    cut = _mdx_statement_body_offset(mdx)
    return mdx[:cut] if cut else ""






# MDX member/set FUNCTIONS and PROPERTIES that legally follow ``[Measures].``.
# Deep-review R4 finding 1: the bare alternative above has no positional anchor,
# so it matches any identifier in that position — and in real MDX an identifier
# after ``[Measures].`` is more often a function/property than a member name.
# The reference scan has to earn that guarantee explicitly. Collecting one of these
# as a measure makes ``_mdx_to_sql`` refuse the whole statement with a FALSE
# "Measure not available to this persona: MEMBERS" — a legal pivot denied, with
# a message that misdirects an admin to the persona configuration.
#
# The denylist applies ONLY to the bare alternative. A real measure may
# legitimately be named "Count"; referenced as ``[Measures].[Count]`` it is
# still collected, and still fails loud under Bug-1067 when the persona hides it.


def _is_constant_calc_probe(
    declared_members: dict[str, str],
    axis_measure_refs: list[str],
    *,
    parsed_statement: ParsedMDX | None = None,
) -> bool:
    """True when every ``WITH MEMBER`` is a numeric literal and the axes use only
    those members (Bug-9883: Excel's ``COUNT(<set>)`` probe after reduction)."""
    if not declared_members or not axis_measure_refs:
        return False
    declared = {name.casefold() for name in declared_members}
    if parsed_statement is None:
        return False
    expressions = {
        name: member.expression
        for member in parsed_statement.with_members
        if (name := _mdx_measure_member_name(member.name))
    }
    if not declared.issubset({name.casefold() for name in expressions}):
        return False
    for expr in expressions.values():
        parsed = parse_mdx_expression(expr or "")
        if (
            parsed.has_error
            or len(parsed.nodes) != 1
            or parsed.nodes[0].kind != "number"
        ):
            return False
    return all(ref.casefold() in declared for ref in axis_measure_refs)




class DisplayedMeasureUndefined(ValueError):
    """A measure the statement itself displays has no value at its grain.

    ``measures`` are the model measures concerned, as the model names them.
    """

    def __init__(self, measures: list[str]):
        super().__init__(", ".join(measures))
        self.measures = tuple(measures)




def _displayed_model_measures(
    statement: str,
    axis_and_where_text: str,
    *,
    constant_measure_names: set[str] | None = None,
) -> list[str]:
    """The model measures *statement* names on its axes or in its slicer.

    These are the measures the user placed on the report. A measure that only
    a calculated member reads is not one of them, and neither is the
    calculated member itself (declared in the statement, or earlier in the
    session and written into it as a ``WITH MEMBER``).
    """
    is_non_sql = _non_sql_measure_test(constant_measure_names)
    declared = {name.lower() for name in _mdx_declared_calc_measures(statement)}
    return [
        name for name in _mdx_measure_refs_any_form(axis_and_where_text)
        if not is_non_sql(name) and name.lower() not in declared
    ]









def _mdx_axis_expr(mdx: str, axis_num: int) -> str:
    """The set expression of axis 0 (COLUMNS) or 1 (ROWS).

    Without ``NON EMPTY`` and without the axis's DIMENSION PROPERTIES list
    (Bug-6698: real Excel decorates every axis with level-qualified property
    references that look like member selections; they are axis metadata, never
    members).

    Bug-8721 (L18): read from the MDX parser, so the axes are found by their
    ``ON`` clause whatever order they are written in (Bug-8281: ROWS before
    COLUMNS) and a comma inside a WITH calculation can never anchor an axis
    (Bug-8750). A statement that does not parse has no readable axes.
    """
    axis = _mdx_parsed_axis(mdx, axis_num)
    return axis.raw_expr if axis is not None else ""


def _mdx_axis_has_non_empty(mdx: str, axis_num: int) -> bool:
    """Return True when the axis set carries a leading ``NON EMPTY`` (Bug-6658).

    ``_mdx_axis_expr`` drops ``NON EMPTY``, so it cannot tell an explicit NON
    EMPTY axis from a plain one. The Execute path restores zero-fact members
    ("Show items with no data") when NON EMPTY is ABSENT and prunes them when
    it is present. Bug-8721 (L18): read from the parsed axis (Bug-8750/Opus R1
    F3: never from another axis's fragment or the WITH prelude).
    """
    axis = _mdx_parsed_axis(mdx, axis_num)
    return bool(axis is not None and axis.non_empty)


# Anything in a WHERE other than _SLICER_TRANSLATED_FUNCS (KPI members,
# parameter binding) is a set expression the member-filter extractor cannot turn
# into a filter; reduce_set_slicers replaces the ones it can evaluate.


def _assert_slicer_is_translatable(mdx: str) -> None:
    """Refuse a WHERE slicer the member-filter extractor would silently drop.

    Bug-9883 (owner Excel session 2026-09-30): ``CUBEVALUE(conn, <CUBESET>,
    measure)`` sends ``WITH MEMBER [D].[H].[XL_SD0] AS 'AGGREGATE(<set>)' ...
    WHERE([D].[H].[XL_SD0])``, and a saved set in a slicer inlines to
    ``WHERE(TopCount(...))``. Neither names an enumerated member, so no filter
    was produced, the Bug-1060 member audit had nothing to check, and the query
    ran unfiltered: the grand total was returned as the set's value. Such a
    slicer is refused until set slicers are evaluated.

    Bug-8721 (L18): the slicers (the statement's own and every subselect's),
    their function calls and the declared calculated members come from the MDX
    parser. A statement that does not parse is left to the admission gate,
    which refuses it.
    """
    parsed = _parse_mdx_without_comments(mdx)
    if parsed.has_error:
        return
    declared = [
        re.sub(r"\s+", "", m.name) for m in parsed.with_members
        if not re.sub(r"\s+", "", m.name).lower().startswith("[measures].")
    ]
    level: ParsedMDX | None = parsed
    while level is not None:
        where = level.where_text.strip()
        if where:
            _assert_one_slicer_translatable(where, declared)
        level = level.subselect


def _assert_one_slicer_translatable(where: str, declared: list[str]) -> None:
    assert_no_unapplied_navigation(where)
    expr = parse_mdx_expression(where)
    for node in expr.walk():
        if node.kind == "call" and node.name.upper() not in _SLICER_TRANSLATED_FUNCS:
            raise ValueError(
                f"A {node.name}() set in the WHERE slicer is not supported yet; "
                "the query was refused rather than run unfiltered. Put the members "
                "in the slicer explicitly, or place the set on an axis."
            )
    refs = [re.sub(r"\s+", "", n.text).lower() for n in expr.walk() if n.kind == "ref"]
    for name in declared:
        if any(name.lower() in ref for ref in refs):
            raise ValueError(
                f"The calculated member {name} in the WHERE slicer (for example "
                "a CUBEVALUE over a CUBESET) is not supported yet; the query was "
                "refused rather than run unfiltered."
            )


def _mdx_where_expr(mdx: str) -> str:
    """The WHERE slicer as written, without its tuple parentheses.

    ``WHERE ({[Dim].[Hier].[M1], [Dim].[Hier].[M2]}, [Measures].[X])`` gives
    ``{[Dim].[Hier].[M1], [Dim].[Hier].[M2]}, [Measures].[X]``; a bare
    single-member slicer (``WHERE [Region].[Region].[EMEA]``, Bug-8383) gives
    the member. Excel's ``WHERE([Dim]...)`` with no space (Bug-9883) is the same.

    Bug-8721 (L18): read from the MDX parser. Only the statement's own slicer
    counts: a WHERE inside a calculated-member body, a caption, a comment or a
    subselect is not it (Bug-8750). A statement that does not parse has no
    readable slicer.
    """
    return _parse_mdx_without_comments(mdx).where_text.strip()


def _mdx_extract_dimensions(
    expr: str,
    *,
    dim_names: set[str] | None = None,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
) -> list[str]:
    """Extract dimension names from parser-owned MDX member references."""
    dim_names = dim_names or set()
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}

    dims: list[str] = []
    seen: set[str] = set()

    def _add(
        dim_name: str,
        hierarchy_name: str | None = None,
        level_name: str | None = None,
    ) -> None:
        resolved = _resolve_hierarchy_dimension_name(
            dim_name=dim_name.strip(),
            hierarchy_name=hierarchy_name,
            level_name=level_name,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if resolved and resolved not in seen:
            seen.add(resolved)
            dims.append(resolved)

    refs = [
        reference.node
        for reference in expression_references(
            expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
        if reference.node.kind == "ref"
    ]
    expansions = {"members", "allmembers"}

    def _optional_tail(segs, end: int, *, key_path: bool) -> int:
        if (
            end < len(segs)
            and segs[end].dotted
            and segs[end].kind in (("key", "name") if not key_path else ("key",))
        ):
            end += 1
            while end < len(segs) and segs[end].kind == "key" and not segs[end].dotted:
                end += 1
        if (
            end < len(segs)
            and segs[end].kind == "ident"
            and segs[end].dotted
            and segs[end].text.casefold() in expansions
        ):
            end += 1
        return end

    # Preserve the old extractor's pass precedence: explicit levels first,
    # then key members, All members, bare hierarchies, and single-name levels.
    # Within each pass, parser segments replace the former bracket regexes.
    for node in refs:
        segs = node.segments
        index = 0
        while index < len(segs):
            if _name_chain(segs, index, 3):
                end = _optional_tail(segs, index + 3, key_path=False)
                _add(segs[index].text, segs[index + 1].text, segs[index + 2].text)
                index = max(index + 1, end)
            else:
                index += 1

    for node in refs:
        segs = node.segments
        index = 0
        while index < len(segs):
            if (
                _name_chain(segs, index, 2)
                and index + 2 < len(segs)
                and segs[index + 2].dotted
                and segs[index + 2].kind == "key"
            ):
                end = _optional_tail(segs, index + 2, key_path=True)
                _add(segs[index].text, segs[index + 1].text, None)
                index = max(index + 1, end)
            else:
                index += 1

    for node in refs:
        segs = node.segments
        index = 0
        while index < len(segs):
            if (
                _name_chain(segs, index, 2)
                and index + 2 < len(segs)
                and segs[index + 2].dotted
                and segs[index + 2].kind == "name"
                and segs[index + 2].text.strip().casefold() in {"all", "(all)"}
            ):
                end = _optional_tail(segs, index + 3, key_path=False)
                _add(segs[index].text, segs[index + 1].text, None)
                index = max(index + 1, end)
            else:
                index += 1

    for node in refs:
        segs = node.segments
        index = 0
        while index + 1 < len(segs):
            if (
                _name_chain(segs, index, 2)
                and (index == 0 or not segs[index].dotted)
                and not (
                    index + 2 < len(segs)
                    and segs[index + 2].dotted
                    and segs[index + 2].kind in ("name", "key")
                )
            ):
                end = _optional_tail(segs, index + 2, key_path=False)
                _add(segs[index].text, segs[index + 1].text, None)
                index = max(index + 1, end)
            else:
                index += 1

    for node in refs:
        segs = node.segments
        index = 0
        while index + 1 < len(segs):
            if (
                _plain_name(segs[index])
                and (index == 0 or not segs[index].dotted)
                and segs[index + 1].kind == "ident"
                and segs[index + 1].dotted
                and segs[index + 1].text.casefold() in expansions
            ):
                _add(segs[index].text, None, None)
                index += 2
            else:
                index += 1

    return dims


def _mdx_extract_subselect_filters(
    mdx: str,
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Extract dimension member filters from all subselect nesting levels.

    Walks nested ``FROM (SELECT {members} ON 0 FROM (...))`` subselects and
    merges filters from every level.  Returns ``dim_name -> [member_caption, ...]``.

    Bug-8721 (L18): the subselect chain, each level's WHERE slicer and every
    axis member set come from the MDX parser. An unparseable statement is
    refused: a restriction that cannot be read must never be dropped.
    """
    merged: dict[str, list[str]] = {}
    parsed = _parse_mdx_without_comments(mdx)
    if parsed.has_error and parsed.contains_subselect:
        raise ValueError(
            "The subselect (slicer) of this MDX statement could not be parsed, "
            "so its member filters cannot be proven. The statement was refused "
            "rather than run without them."
        )

    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    declared_hierarchies = {
        str(name).casefold()
        for name in (*hierarchy_level_dim_map.keys(), *hierarchy_default_dim_map.keys())
    }

    def _scope_identity(expression: str) -> tuple[set[str], set[tuple[str, str]]]:
        dimensions = set(_mdx_extract_dimensions(
            expression,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        ))
        hierarchies: set[tuple[str, str]] = set()
        for reference in expression_references(
            expression,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        ):
            node = reference.node
            if node.kind != "ref":
                continue
            if _measure_ref_name(node) is not None:
                continue
            segments = node.segments
            for index in range(len(segments) - 1):
                if (
                    _name_chain(segments, index, 2)
                    and segments[index + 1].text.strip().casefold()
                    in declared_hierarchies
                ):
                    hierarchies.add((
                        segments[index].text.strip().casefold(),
                        segments[index + 1].text.strip().casefold(),
                    ))
        return dimensions, hierarchies

    # An inner WHERE in MDX establishes a default member. If an enclosing
    # SELECT axis or WHERE chooses that same dimension/hierarchy, flattening the
    # inner default into a permanent SQL predicate changes its meaning.
    # An enclosing WHERE that names the same member keeps the default (Excel
    # writes its report filter around a Top 10 ranking and around the report),
    # and the All member restricts nothing, so neither is a conflict.
    def _slicer_members(expression: str) -> list[str]:
        try:
            return _tuple_members(expression if expression.lstrip().startswith("(") else f"({expression})")
        except ValueError:
            return [expression]

    enclosing_contexts = [parsed.where_text]
    enclosing_contexts.extend(axis.raw_expr for axis in parsed.axes)
    sub = parsed.subselect
    while sub is not None:
        if sub.where_text.strip():
            defaults = [member for member in _slicer_members(sub.where_text)
                        if not _is_all_reference(next(iter(parse_mdx_expression(member).nodes), None))]
            for enclosing in enclosing_contexts:
                if not enclosing.strip():
                    continue
                kept = set(_slicer_members(enclosing))
                where_dimensions, where_hierarchies = _scope_identity(
                    ", ".join(member for member in defaults if member not in kept))
                outer_dimensions, outer_hierarchies = _scope_identity(enclosing)
                if (
                    where_dimensions.intersection(outer_dimensions)
                    or where_hierarchies.intersection(outer_hierarchies)
                ):
                    raise ValueError(
                        "An inner subselect WHERE default member is overridden "
                        "by an outer selection; this context cannot be "
                        "represented safely."
                    )
        # A subselect's WHERE establishes its default-member context; its axes
        # select members within that context. The guard above refuses the cases
        # where an enclosing selection overrides this default.
        # Bug-6698: the parser keeps an axis's DIMENSION PROPERTIES list apart
        # from its member set, so level-qualified property references
        # ([D].[H].[L].[MEMBER_KEY]) never read as member selections.
        selections = [(sub.where_text, False)]
        selections.extend((axis.raw_expr, True) for axis in sub.axes)
        for sub_text, is_axis in selections:
            if not sub_text.strip():
                continue
            for expression in embedded_expressions(
                sub_text, include_single_quoted_bodies=False, require_valid_embedded=True,
            ):
                for node in expression.walk():
                    if node.kind == "call" and node.name.casefold() in {"iif", "nonempty"}:
                        raise ValueError(
                            f"The {node.name.upper()}() set in this subselect could not be resolved before "
                            "applying its member filters. Select the members explicitly."
                        )
            full_levels: set[str] = set()
            if is_axis:
                sub_text, full_levels = subselect_axis_population(
                    sub_text, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
                )
            level_filters = _mdx_extract_where_filters(
                sub_text, dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
                exclude_level_expansions=is_axis,
                allow_correlated_tuples=is_axis,
            )
            if full_levels:
                level_filters.setdefault(_CORRELATED_FILTER_KEY, []).extend(
                    json.dumps({"full_level": dim}) for dim in sorted(full_levels)
                )
            # The members left out are read completely; check the rest.
            _, sub_text = _excluded_member_selection(
                sub_text, dim_names, hierarchy_level_dim_map or {}, hierarchy_default_dim_map or {},
            )
            assert_no_unapplied_navigation(
                sub_text, declared_hierarchies | {name.casefold() for name in dim_names},
            )
            if not sub_text:
                pass
            elif is_axis:
                _assert_axis_member_references_applied(
                    sub_text, level_filters, dim_names,
                    hierarchy_level_dim_map=hierarchy_level_dim_map,
                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                )
            else:
                _assert_where_members_applied(
                    sub_text, level_filters, dim_names,
                    hierarchy_level_dim_map=hierarchy_level_dim_map,
                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                )
            _merge_mdx_member_filter_scope(
                merged, level_filters, context="nested subselect restrictions",
            )
        enclosing_contexts.extend(axis.raw_expr for axis in sub.axes)
        if sub.where_text.strip():
            enclosing_contexts.append(sub.where_text)
        sub = sub.subselect
    return merged


def _merge_mdx_member_filter_scope(
    target: dict[str, list[Any]],
    incoming: dict[str, list[Any]],
    *,
    context: str,
) -> None:
    """Combine independent scope restrictions without widening their members."""
    def _unique_typed(values: list[Any]) -> list[Any]:
        result: list[Any] = []
        seen: set[tuple[type, Any]] = set()
        for value in values:
            identity = member_key_identity(value)
            if identity not in seen:
                seen.add(identity)
                result.append(value)
        return result

    def _is_range(value: Any) -> bool:
        return isinstance(value, str) and value.startswith(_RANGE_PREFIX)

    for dim, values in incoming.items():
        new_values = _unique_typed(values)
        if dim not in target:
            target[dim] = new_values
            continue
        current = _unique_typed(target[dim])
        if dim == _CORRELATED_FILTER_KEY:
            # Each correlated selection is its own restriction; all apply.
            target[dim] = _unique_typed([*current, *new_values])
            continue
        if not current or not new_values:
            target[dim] = []
            continue
        # Bug-10864: a range and a member list on one field intersect by
        # keeping both: the builder renders each range as BETWEEN and the
        # members as one IN, joined with AND. Two member lists intersect
        # directly, and stay empty when they share nothing.
        ranges = _unique_typed([
            value for value in (*current, *new_values) if _is_range(value)
        ])
        current_members = [v for v in current if not _is_range(v)]
        new_members = [v for v in new_values if not _is_range(v)]
        if current_members and new_members:
            permitted = {member_key_identity(value) for value in new_members}
            members = [
                value for value in current_members
                if member_key_identity(value) in permitted
            ]
            if not members:
                target[dim] = []
                continue
        else:
            members = current_members or new_members
        target[dim] = [*ranges, *members]


def _mdx_subselect_where_texts(mdx: str) -> list[str]:
    """The WHERE slicer of every subselect level, outermost first."""
    texts: list[str] = []
    sub = _parse_mdx_without_comments(mdx).subselect
    while sub is not None:
        if sub.where_text.strip():
            texts.append(sub.where_text.strip())
        sub = sub.subselect
    return texts






def _name_chain(segs, start: int, count: int) -> bool:
    """True when *count* name segments form a dotted hierarchy path."""
    end = start + count
    return (
        end <= len(segs)
        and all(_plain_name(segs[index]) for index in range(start, end))
        and all(segs[index].dotted for index in range(start + 1, end))
    )












def _differently_listed_column(statement: str, dim_names: set[str], **maps: Any) -> str | None:
    """A column of which the two axes list different members, or None."""
    listed: list[dict[str, set]] = []
    for axis in (0, 1):
        filters = _mdx_extract_axis_member_filters(_mdx_axis_expr(statement, axis), dim_names, **maps)
        values = {
            dim: set(map(member_key_identity, keys))
            for dim, keys in filters.items() if dim != _CORRELATED_FILTER_KEY
        }
        for entry in _correlated_filter_entries(filters):
            for dim, key in (pair for alternative in entry.get("any", ()) for pair in alternative):
                values.setdefault(dim, set()).add(member_key_identity(key))
        listed.append(values)
    return next((dim for dim in listed[0] if dim in listed[1] and listed[0][dim] != listed[1][dim]), None)


def _mdx_extract_axis_member_filters(
    axis_expr: str,
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
    calc_members: list[Any] | None = None,
) -> dict[str, list[str]]:
    """Extract dimension filters from an *enumerated member set* on ROWS/COLUMNS.

    Bug-5548: an explicit set of members on an axis
    (``{[cat].[cat].&[Shoes], [cat].[cat].&[Music]}`` — key form — or
    ``{[cat].[cat].[Shoes], ...}`` — caption form) must restrict the result to
    exactly those members. The axis dimension is already added to GROUP BY by
    ``_mdx_extract_dimensions``; this turns the enumerated members into a
    ``WHERE col IN (...)`` filter so the level is restricted rather than fully
    expanded. Server-defined named sets inlined by ``_inline_named_sets``
    (Bug-5499) land here too, so named member lists finally filter.

    A bare ``.Members`` / ``.Children`` / ``.AllMembers`` level expansion is
    deliberately ignored (``exclude_level_expansions=True``), so the existing
    full-level path is preserved with no regression.

    Returns ``dim_name -> [member, ...]`` (same shape as the WHERE extractor),
    ready to merge into ``where_filters`` and feed ``_build_where_sql_clauses``.

    Bug-9779b: a DRILL TARGET is masked out first. ``DrilldownMember(set,
    targets, [hier])`` names, in its second argument, which members change drill
    state -- NOT which rows the axis contains. Treating a target as a member
    filter INVERTS a collapse: Excel's collapse of CREDIT produced
    ``WHERE account_type = 'CREDIT'``, so the response hid the SIBLINGS and kept
    the children, the exact opposite of what was asked. The axis audit already
    treats these spans as non-filters; masking here is what makes the extractor
    agree, so there is ONE definition of "not a filter" rather than two that
    disagree.

    Masked with spaces of identical length so every span this function's callers
    computed against ``axis_expr`` stays valid.
    """
    masked = axis_expr
    for start, end in _drill_target_spans(axis_expr):
        masked = masked[:start] + (" " * (end - start)) + masked[end:]
    selected_groups = []
    if calc_members:
        from src.dax.mdx_calc_members import (
            aggregate_group_paths,
            filter_aggregate_group_paths_by_ancestors,
            selected_aggregate_axis_members,
        )

        selected_groups = selected_aggregate_axis_members(masked, calc_members)
    masked_for_where = masked
    if selected_groups:
        seen_set_spans: set[tuple[int, int]] = set()
        for sel in selected_groups:
            start, end = sel.set_span
            if start >= 0 and end > start and (start, end) not in seen_set_spans:
                seen_set_spans.add((start, end))
                masked_for_where = (
                    masked_for_where[:start]
                    + (" " * (end - start))
                    + masked_for_where[end:]
                )
    # Every tuple of a written list is one cell of the axis. The measure of a
    # cell, and an All member that every cell has, restrict no rows (Bug-19518).
    has_points = False
    for axis_set in () if selected_groups else reversed(parse_mdx_expression(masked).nodes):
        points = written_points(masked[axis_set.start:axis_set.end])
        if not points:
            continue
        has_points = True
        grammars = [[parse_member_uname(member)[2] for member in point] for point in points]
        kept = [
            position for position in range(len(points[0]))
            if any(row[position] != grammars[0][position] for row in grammars)
            or grammars[0][position] not in {"measure", "all"}
        ]
        selected = dict.fromkeys(
            ", ".join(point[position] for position in kept) for point in points
        )
        rows_of_points = "{" + ", ".join(
            member if len(kept) == 1 else f"({member})" for member in selected
        ) + "}" if kept else ""
        masked_for_where = (
            masked_for_where[:axis_set.start] + rows_of_points + masked_for_where[axis_set.end:]
        )
    filters = _mdx_extract_where_filters(
        masked_for_where,
        dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
        exclude_level_expansions=True,
        # An empty display axis (often the measure axis) has no cells, but
        # does not remove the members requested on the other display axis.
        empty_set_is_filter=False,
        # A displayed All member is a subtotal coordinate. Its population is
        # handled separately from the detail members on the same axis.
        all_member_selects_scope=False,
        allow_correlated_tuples=has_points,
    )
    if not selected_groups:
        return filters

    _level_dims_by_hierarchy = {
        hierarchy: list(levels.values())
        for hierarchy, levels in (hierarchy_level_dim_map or {}).items()
    }

    # Group selected calculated-group occurrences by their enclosing axis set so
    # multiple groups, ancestor-qualified occurrences and explicit ordinary peers
    # in one set form a single governed union without polluting other factors.
    groups_by_set: dict[tuple[int, int], list[Any]] = {}
    for sel in selected_groups:
        groups_by_set.setdefault(sel.set_span, []).append(sel)

    for _set_span, group_selections in groups_by_set.items():
        has_full_level = any(sel.has_full_level for sel in group_selections)
        resolved_multi: list[tuple[Any, str, list[tuple[tuple[str, Any], ...]]]] = []
        for sel in group_selections:
            calc = sel.calc
            group_paths = aggregate_group_paths(calc, _level_dims_by_hierarchy)
            if group_paths is not None:
                target, paths = group_paths
                names = [text for kind, text, _dotted in calc.member_path if kind == "name"]
                if len(names) >= 4:
                    declared = (hierarchy_level_dim_map or {}).get(names[1], {}).get(names[2])
                    if declared is not None and declared != target:
                        raise ValueError(
                            f"The custom group '{calc.name}' is declared on level "
                            f"'{names[2]}' but its members belong to another level."
                        )
                resolved_multi.append((sel, target, paths))
            elif len(getattr(sel.ref, "segments", ())) < 3:
                raise ValueError(
                    "The selected Aggregate calculated member could not be matched "
                    "to its declared axis filter."
                )

        if resolved_multi and len(resolved_multi) != len(group_selections):
            raise ValueError(
                "An Aggregate calculated member cannot mix flat and multi-level "
                "hierarchy paths in the same axis set."
            )

        if has_full_level:
            # A union with the complete level remains the complete level:
            # masking this set already prevented its group token from creating
            # a spurious filter while preserving independent filters on other
            # hierarchies or ancestors.
            continue

        if resolved_multi:
            alternatives: list[list[list[Any]]] = []
            seen_alts: set[str] = set()

            def _add_alt(alt: list[list[Any]]) -> None:
                encoded = json.dumps(alt, ensure_ascii=False)
                if encoded not in seen_alts:
                    seen_alts.add(encoded)
                    alternatives.append(alt)

            for sel, _target, paths in resolved_multi:
                matching_paths = filter_aggregate_group_paths_by_ancestors(
                    paths, sel.ancestor_keys, sel.ancestor_typed_mask,
                )
                for path in matching_paths:
                    _add_alt([[dimension, encode_member_key_token(key)] for dimension, key in path])

            for ord_ref in group_selections[0].explicit_ordinary_refs:
                _hier, ord_level, _grammar, ord_keys = parse_member_uname(ord_ref.text)
                if not ord_keys:
                    continue
                dim_part = ord_ref.segments[0].text.strip()
                hier_part = ord_ref.segments[1].text.strip()
                target = _resolve_hierarchy_dimension_name(
                    dim_name=dim_part,
                    hierarchy_name=hier_part,
                    level_name=ord_level,
                    dim_names=dim_names,
                    hierarchy_level_dim_map=hierarchy_level_dim_map or {},
                    hierarchy_default_dim_map=hierarchy_default_dim_map or {},
                )
                if not target or target not in dim_names:
                    raise ValueError(
                        f"Composite member path {ord_keys} uses an unresolved "
                        "hierarchy level; refusing the selection."
                    )
                dims_ordered = (
                    _level_dims_by_hierarchy.get(hier_part.casefold())
                    or _level_dims_by_hierarchy.get(dim_part.casefold())
                )
                if len(ord_keys) > 1:
                    if not dims_ordered or target not in dims_ordered:
                        raise ValueError(
                            f"Composite member path {ord_keys} on '{target}' cannot be aligned "
                            "to declared hierarchy levels; refusing the selection."
                        )
                    level_idx = dims_ordered.index(target)
                    if len(ord_keys) > level_idx + 1:
                        raise ValueError(
                            f"Composite member path {ord_keys} is deeper than the declared "
                            f"levels above '{target}'; refusing the selection."
                        )
                    aligned_dims = dims_ordered[level_idx + 1 - len(ord_keys):level_idx + 1]
                    _add_alt([
                        [dimension, encode_member_key_token(key)]
                        for dimension, key in zip(aligned_dims, ord_keys)
                    ])
                else:
                    _add_alt([[target, encode_member_key_token(ord_keys[0])]])

            entry = json.dumps({"any": alternatives}, ensure_ascii=False)
            filters.setdefault(_CORRELATED_FILTER_KEY, [])
            if entry not in filters[_CORRELATED_FILTER_KEY]:
                filters[_CORRELATED_FILTER_KEY].append(entry)
            continue

        # Flat dimension calculated-group set (optionally mixed with explicit ordinary members).
        dim_key = next(
            (
                name for name in dim_names
                if name.casefold() == str(group_selections[0].calc.dim_name).strip().casefold()
            ),
            None,
        )
        if dim_key is None:
            raise ValueError(
                "The selected Aggregate calculated member does not resolve to a "
                "declared dimension."
            )
        expanded_values: list[Any] = []
        seen_ids: set[tuple[type, Any]] = set()

        def _append_unique(item: Any) -> None:
            identity = member_key_identity(item)
            if identity not in seen_ids:
                seen_ids.add(identity)
                expanded_values.append(item)

        for ord_ref in group_selections[0].explicit_ordinary_refs:
            _hier, _level, _grammar, ord_keys = parse_member_uname(ord_ref.text)
            if ord_keys:
                _append_unique(ord_keys[-1])
        for sel in group_selections:
            for member in sel.calc.aggregate_members:
                _append_unique(member)

        if dim_key in filters:
            _merge_mdx_member_filter_scope(
                filters, {dim_key: expanded_values}, context="axis calculated-group selection",
            )
        else:
            filters[dim_key] = expanded_values

    return filters


def _drill_target_spans(expr: str) -> list[tuple[int, int]]:
    """Spans of the DRILL-TARGET argument of each drill call in *expr*.

    ``DrilldownMember(set, targets, [hier])`` and its Drillup/Toggle siblings
    take, as their SECOND argument, the members to expand or collapse. Those
    references say WHICH members change drill state -- they do not restrict
    which rows the axis contains, so they can never be "applied as a filter".

    Exempting them is safe in the direction that matters to the axis audit: a
    drill target is drawn from the set in the FIRST argument, which is itself
    audited in full, so a target can only narrow or deepen a set that was
    already checked -- it can never widen the query beyond it.

    The existing MDX parser supplies the call, argument commas and character
    spans. The argument is a nested set expression (Excel sends
    ``{-{[d].[h].[l].&[k]}}``), and parser-owned boundaries keep a comma or
    bracket inside a key from exempting the wrong span. Unbalanced or truncated
    input yields NO span, so a statement this cannot parse stays fully audited.
    """
    parsed = parse_mdx_expression(expr)
    if parsed.has_error:
        return []

    spans: list[tuple[int, int]] = []
    drill_calls = {"drilldownmember", "drillupmember", "toggledrillstate"}
    for node in parsed.walk():
        if node.kind != "call" or node.name.casefold() not in drill_calls:
            continue

        # Use the parser's top-level comma nodes as argument boundaries. The
        # bounds come from the call parentheses and commas themselves, rather
        # than the first/last child, so leading and trailing whitespace (and
        # comments ignored as grammar extras) retain the old span convention.
        commas = [item.start for item in node.items if item.kind == "comma"]
        if not commas:
            continue
        boundaries = [node.inner[0], *commas, node.inner[1]]
        if len(boundaries) >= 3:
            first_comma = next(item for item in node.items if item.kind == "comma")
            spans.append((first_comma.end, boundaries[2]))

    return spans


def _iter_member_references(
    expr: str,
    *,
    exclude_level_expansions: bool = False,
    dim_names: set[str] | None = None,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
):
    """Yield enumerated member references as (span, dim, hierarchy, level, ref).

    The four historical shapes are read from parser-owned references and
    segments. Spans come from the CST, and parse errors fail closed. Axis-only
    exemptions remain separate from the strict WHERE audit.
    """
    parsed = parse_mdx_expression(expr)
    if parsed.has_error:
        raise ValueError(
            "The MDX member expression could not be parsed, so its member "
            "filters cannot be proven. The statement was refused rather than "
            "run without them."
        )

    dim_names = dim_names or set()
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    declared_dimensions = {name.strip().casefold() for name in dim_names}
    declared_hierarchies = {
        name.strip().casefold()
        for name in (*hierarchy_level_dim_map, *hierarchy_default_dim_map)
    }
    refs = [
        reference.node
        for reference in expression_references(
            expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
        if reference.node.kind == "ref"
    ]
    hierarchy_argument_spans: set[tuple[int, int]] = set()

    def _bare_hierarchy_node(nodes: tuple[MdxNode, ...]) -> MdxNode | None:
        if len(nodes) != 1:
            return None
        node = nodes[0]
        while node.kind == "group" and len(node.items) == 1:
            node = node.items[0]
        segs = node.segments
        if (
            node.kind == "ref"
            and len(segs) == 2
            and segs[0].kind == "name"
            and not segs[0].dotted
            and segs[1].kind == "name"
            and segs[1].dotted
        ):
            return node
        return None

    for node in parsed.walk():
        if node.kind != "call" or node.name.casefold() != "drilldownmember":
            continue
        args = node.args()
        if len(args) >= 3:
            hierarchy_arg = _bare_hierarchy_node(args[2])
            if hierarchy_arg is not None:
                hierarchy_argument_spans.add(
                    (hierarchy_arg.start, hierarchy_arg.end)
                )

    consumed: set[int] = set()  # source positions already read as a member

    def _overlaps(span: tuple[int, int]) -> bool:
        return span[0] in consumed

    def _span(segs, start_index: int, end_index: int) -> tuple[int, int]:
        start = segs[start_index].start
        end = segs[end_index - 1].end
        if start < 0 or end < start:
            raise ValueError(
                "The MDX parser did not provide member source bounds; refusing "
                "to run the query without a complete member audit."
            )
        return start, end

    def _expansion_follows(segs, end_index: int) -> bool:
        if not exclude_level_expansions or end_index >= len(segs):
            return False
        nxt = segs[end_index]
        return (
            nxt.kind == "ident"
            and nxt.dotted
            and nxt.text.casefold() in {"members", "allmembers", "children"}
        )

    def _all_member_name(seg) -> bool:
        return seg.kind == "name" and seg.text.strip().casefold() in {"all", "(all)"}

    def _declared_hierarchy(segs) -> bool:
        if (
            len(segs) != 2
            or segs[0].kind != "name"
            or segs[0].dotted
            or segs[1].kind != "name"
            or not segs[1].dotted
        ):
            return False
        dim = segs[0].text.strip().casefold()
        hierarchy = segs[1].text.strip().casefold()
        if dim != hierarchy:
            return False
        return dim in declared_dimensions or dim in declared_hierarchies

    def _ref_text(segs, start_index: int, end_index: int) -> str:
        return ".".join(_bracket_text(seg) for seg in segs[start_index:end_index])

    # Explicit level: [Dim].[Hier].[Level].&[key] / .[Member]. Preserve the
    # original first-character span for a following identifier navigation.
    explicit_candidates: list[
        tuple[tuple[int, int], str, str, str, str, str, bool]
    ] = []
    for node in refs:
        segs = node.segments
        for start_index, names, _tail, end_index in _segment_windows(
            segs,
            need_names=3,
            tail="keys_or_caption",
            guard=lambda _segs, _end: True,
            greedy=False,
            include_start=True,
        ):
            tail = segs[end_index - 1]
            explicit_candidates.append((
                _span(segs, start_index, end_index),
                names[0], names[1], names[2],
                _ref_text(segs, start_index, start_index + 3),
                tail.kind, _all_member_name(tail),
            ))
        for start_index, names, _tail, end_index in _segment_windows(
            segs,
            need_names=3,
            tail="member_end",
            guard=lambda _segs, _end: True,
            include_start=True,
        ):
            if end_index >= len(segs):
                continue
            tail = segs[end_index]
            if not (
                tail.kind == "ident"
                and tail.dotted
                and tail.text[:1]
                and tail.text[0].isascii()
                and (tail.text[0].isalpha() or tail.text[0] == "_")
            ):
                continue
            if segs[start_index].start < 0 or tail.start < segs[start_index].start:
                raise ValueError(
                    "The MDX parser did not provide member source bounds; refusing "
                    "to run the query without a complete member audit."
                )
            explicit_candidates.append((
                (segs[start_index].start, tail.start + 1),
                names[0], names[1], names[2],
                _ref_text(segs, start_index, start_index + 3), "ident", False,
            ))

    cursor = -1
    for span, dim, hierarchy, level, ref, tail_kind, is_all in sorted(
        explicit_candidates, key=lambda item: item[0][0],
    ):
        if span[0] < cursor:
            continue
        consumed.update(range(*span))
        cursor = span[1]
        if exclude_level_expansions and tail_kind == "ident":
            continue
        if is_all:
            continue
        yield span, dim, hierarchy, level, ref

    # Hierarchy key-member references: [Dim].[Hier].&[key path].
    for node in refs:
        segs = node.segments
        for start_index, names, _keys, end_index in _segment_windows(
            segs,
            need_names=2,
            tail="key_path",
            guard=lambda _segs, _end: True,
            include_start=True,
        ):
            span = _span(segs, start_index, end_index)
            if _overlaps(span):
                continue
            consumed.update(range(*span))
            if _expansion_follows(segs, end_index):
                continue
            if _all_member_name(segs[end_index - 1]):
                continue
            yield (
                span, names[0], names[1], None,
                _ref_text(segs, start_index, start_index + 2),
            )

    # Hierarchy caption references: [Dim].[Hier].[Member].
    for node in refs:
        segs = node.segments
        for start_index, names, _tail, end_index in _segment_windows(
            segs,
            need_names=3,
            tail="member_end",
            guard=lambda _segs, _end: True,
            include_start=True,
        ):
            span = _span(segs, start_index, end_index)
            if _overlaps(span):
                continue
            consumed.update(range(*span))
            if _expansion_follows(segs, end_index):
                continue
            if _all_member_name(segs[end_index - 1]):
                continue
            yield (
                span, names[0], names[1], None,
                _ref_text(segs, start_index, end_index),
            )

    # Single-bracket attribute members: [Dim].&[key] / [Dim].[Member].
    for node in refs:
        segs = node.segments
        if len(segs) < 2:
            continue
        first, second = segs[0], segs[1]
        if not (
            first.kind == "name"
            and not first.dotted
            and second.dotted
            and second.kind in ("key", "name")
        ):
            continue
        span = _span(segs, 0, 2)
        if _overlaps(span) or _expansion_follows(segs, 2):
            continue
        if _all_member_name(second):
            continue
        if exclude_level_expansions and span in hierarchy_argument_spans:
            continue
        if exclude_level_expansions and _declared_hierarchy(segs):
            continue
        yield span, first.text, None, None, _bracket_text(first)

def _resolve_audited_member_dimension(
    dim: str,
    hierarchy: str | None,
    level: str | None,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> str | None:
    """Resolve one audited member reference to a known dimension name.

    ``None`` means the reference does not resolve — both audits treat that as a
    hard failure. Measure references are filtered out by the callers before this
    point.
    """
    return _resolve_hierarchy_dimension_name(
        dim_name=dim.strip(),
        hierarchy_name=hierarchy.strip() if hierarchy else None,
        level_name=level.strip() if level else None,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )


def _assert_where_members_applied(
    where_expr: str,
    where_filters: dict[str, list[str]],
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
) -> None:
    """Fail loud when a WHERE-slicer member was not applied as a filter.

    Bug-1060 (fail-open security seam): an MDX Execute WHERE slicer was
    silently dropped — and the query ran UNFILTERED — in two cases: a member
    referencing a dimension/hierarchy the gateway cannot resolve, and a
    single-bracket attribute form (``[business_date_month].&[4]``) the
    extractor does not capture. Either way the dropped filter never reaches the
    router, so the router-side filter-presence audit structurally cannot catch
    it. This check closes the fail-open at the gateway: every dimension member
    reference found in the WHERE clause (measures excluded) MUST resolve to a
    known dimension AND have produced a captured filter; otherwise a ValueError
    is raised, which the Execute handler turns into a clean SOAP Client fault.
    A widened (unfiltered) result is never returned silently.

    Bug-8925: this function serves the WHERE slicer and NOTHING else. The
    ROWS/COLUMNS axis has its own entry point,
    ``_assert_axis_member_references_applied``. The split is deliberate: the axis
    path carries label-filter exemption evidence, and there must be no parameter
    through which that evidence — or any other exemption — can reach the WHERE
    slicer audit and weaken it as collateral damage.
    """
    if not where_expr:
        return
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    # An empty list is an intentional disjoint intersection, not a dropped
    # filter. Missing keys still mean the member could not be applied.
    captured = _member_filter_dimensions(where_filters)

    for _span, dim, hierarchy, level, ref in _iter_member_references(
        where_expr, exclude_level_expansions=False,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    ):
        if dim.strip().lower() == "measures":
            continue
        resolved = _resolve_audited_member_dimension(
            dim, hierarchy, level, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        if not resolved or resolved not in dim_names:
            raise ValueError(
                f"WHERE slicer references an unknown dimension or hierarchy: {ref}"
            )
        if resolved not in captured:
            raise ValueError(
                f"WHERE slicer member {ref} could not be applied as a filter; "
                f"refusing to run the query unfiltered."
            )


def _assert_axis_member_references_applied(
    axis_text: str,
    where_filters: dict[str, list[str]],
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
    translated_label_filters: Sequence[_AppliedLabelFilter] = (),
    calc_members: list[Any] | None = None,
) -> None:
    """Fail loud when a ROWS/COLUMNS axis member reference produced no filter.

    Bug-5548: an enumerated member set on an axis must restrict the level to
    exactly those members. An unknown or partially-resolving set would otherwise
    be silently dropped and the level run unfiltered — the same fail-open seam as
    Bug-1060. Full-level expansions (``.Members`` / ``.Children`` /
    ``.AllMembers``) and ``[All]`` are exempt because they impose no restriction.
    In a subselect the children of one member do restrict;
    ``assert_no_unapplied_navigation`` checks those.

    Bug-8925: a label filter restricts its level through a different channel — a
    rendered ``LIKE`` predicate — so its ``[Dim].[Hier].CurrentMember.Name``
    reference produces no entry in ``where_filters`` and was rejected, faulting
    the whole Execute. ``translated_label_filters`` supplies the missing
    producer/consumer contract as occurrence-bound evidence.

    Exemption rule — CONTAINMENT, not overlap. An enumerated-member match is
    exempt only when it lies ENTIRELY inside a proven translated context span.
    Containment is the safe direction: a match that merely overlaps a translated
    context extends into text that was never proven translated, and exempting it
    would excuse an untranslated reference. Containment is strictly stricter than
    overlap, and it is sufficient here because the audit's member grammar
    (``[Dim].[Hier]``) is a prefix of the translated context
    (``[Dim].[Hier].CurrentMember.Name``).

    Span-identity guard: ``context_span`` is only meaningful against the exact
    string it was measured on. Before any exemption is granted, each span is
    re-sliced out of ``axis_text`` and compared with the ``context_text`` the
    translator recorded. A normalized, stripped or re-concatenated axis string
    would shift every span, and a shifted span grants a SPURIOUS exemption — the
    unsafe direction — so a mismatch raises instead of exempting. That is this
    coverage mechanism failing CLOSED on a shape it cannot account for.
    """
    if not axis_text:
        return
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    # An empty list is an intentional disjoint intersection, not a dropped
    # filter. Missing keys still mean the member could not be applied.
    captured = _member_filter_dimensions(where_filters)

    exempt_spans: list[tuple[int, int]] = []
    for lf in translated_label_filters:
        start, end = lf.context_span
        if (
            start < 0
            or end > len(axis_text)
            or start >= end
            or axis_text[start:end] != lf.context_text
        ):
            raise ValueError(
                "Internal error auditing an axis label filter: the translated "
                "context span does not match the audited axis text; refusing to "
                "run the query rather than exempt an unverified member reference."
            )
        exempt_spans.append((start, end))

    # Bug-9779: drill-target arguments are exempt for the reason given in
    # _drill_target_spans -- they change drill state, they do not filter rows.
    # Added to the SAME exempt-span list the translated label filters use, so
    # there is exactly one exemption mechanism to reason about.
    exempt_spans.extend(_drill_target_spans(axis_text))
    if calc_members:
        from src.dax.mdx_calc_members import selected_aggregate_axis_members

        has_empty_correlated = any(
            entry == {"any": []} for entry in _correlated_filter_entries(where_filters)
        )
        exempt_spans.extend(
            (sel.ref.start, sel.ref.end)
            for sel in selected_aggregate_axis_members(
                axis_text, calc_members,
            )
            if (sel.has_full_level or has_empty_correlated)
            and sel.ref.start >= 0
            and sel.ref.end > sel.ref.start
        )

    def _within_translated_context(span: tuple[int, int]) -> bool:
        start, end = span
        return any(s <= start and end <= e for s, e in exempt_spans)

    for span, dim, hierarchy, level, ref in _iter_member_references(
        axis_text, exclude_level_expansions=True,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    ):
        if dim.strip().lower() == "measures":
            continue
        if _within_translated_context(span):
            continue
        resolved = _resolve_audited_member_dimension(
            dim, hierarchy, level, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        if not resolved or resolved not in dim_names:
            raise ValueError(
                f"Axis member set references an unknown dimension or "
                f"hierarchy: {ref}"
            )
        if resolved not in captured:
            raise ValueError(
                f"Axis member {ref} could not be applied as a filter; "
                f"refusing to run the query unfiltered."
            )


def _find_method(root: ET.Element) -> Optional[ET.Element]:
    """Find the first DISCOVER or EXECUTE element in the SOAP body."""
    # Try SOAP body path
    for ns in (_SOAP_NS, ""):
        body_tag = f"{{{ns}}}Body" if ns else "Body"
        body = root.find(f".//{body_tag}")
        if body is not None:
            for child in body:
                ln = _local_name(child.tag)
                if ln in ("Discover", "Execute"):
                    return child

    # Fallback: scan all descendants
    for el in root.iter():
        if _local_name(el.tag) in ("Discover", "Execute"):
            return el
    return None


def _find_text(parent: ET.Element, local: str) -> Optional[str]:
    """Find first child element with the given local name and return its text."""
    for el in parent.iter():
        if _tag_matches(el.tag, local):
            return (el.text or "").strip() or None
    return None


def _parse_properties(method_el: ET.Element) -> dict[str, str]:
    """Extract Properties/PropertyList children into a dict."""
    props: dict[str, str] = {}
    for el in method_el.iter():
        if _tag_matches(el.tag, "PropertyList"):
            for child in el:
                props[_local_name(child.tag)] = (child.text or "").strip()
    return props


def _parse_xmla_parameters(method_el: ET.Element) -> dict[str, str]:
    """Parse an XMLA Execute ``<Parameters>`` block into ``{canonical_name: value}``.

    Wave C #11: the common scalar XMLA parameter form is
    ``<Parameter><Name>Region</Name><Value>EMEA</Value></Parameter>``. The name is
    canonicalised to ``lower(ltrim('@'))`` so ``Region`` and ``@Region`` map to the
    same declared model parameter. The VALUE is taken as scalar text (which also
    carries the existing JSON multi-value and date-range encodings — the
    query-router resolver decodes those by declared ``param_type``).

    Raises ``ValueError`` (→ SOAP client fault) on a malformed / duplicate /
    table-valued / expression-valued parameter. It does NOT validate that the
    parameter is DECLARED — that check needs the model and is done by the caller.
    Returns ``{}`` when no ``<Parameters>`` block is present.
    """
    container = None
    for el in method_el.iter():
        if _tag_matches(el.tag, "Parameters"):
            container = el
            break
    if container is None:
        return {}

    result: dict[str, str] = {}
    for child in container:
        if not _tag_matches(child.tag, "Parameter"):
            continue
        name: str | None = None
        value_els: list[ET.Element] = []
        for sub in child:
            if _tag_matches(sub.tag, "Name"):
                name = (sub.text or "").strip()
            elif _tag_matches(sub.tag, "Value"):
                value_els.append(sub)
        if not name:
            raise ValueError("An XMLA <Parameter> is missing its <Name>.")
        if len(value_els) != 1:
            raise ValueError(
                f"XMLA parameter '{name}' must have exactly one <Value> "
                "(scalar). Multi-valued/table-valued parameters are not supported."
            )
        value_el = value_els[0]
        # A scalar <Value> carries only text. Element children mean a
        # table-valued (rowset) or expression-valued parameter — not supported.
        if len(list(value_el)) > 0:
            raise ValueError(
                f"XMLA parameter '{name}' is not a scalar value; table-valued and "
                "expression-valued parameters are not supported."
            )
        canonical = name.lstrip("@").strip().lower()
        if not canonical:
            raise ValueError(f"XMLA parameter name '{name}' is not valid.")
        if canonical in result:
            raise ValueError(
                f"XMLA parameter '{name}' is specified more than once."
            )
        result[canonical] = value_el.text or ""
    return result


def _find_command_statement(method_el: ET.Element) -> Optional[str]:
    """Extract the DAX statement from Command/Statement."""
    for el in method_el.iter():
        if _tag_matches(el.tag, "Statement"):
            return (el.text or "").strip() or None
    return None


_SET_EVAL_AXIS0_RE = re.compile(
    r'<Axis name="Axis0">(.*?)</Axis>', re.DOTALL,
)
_SET_EVAL_TUPLE_RE = re.compile(r"<Tuple>(.*?)</Tuple>", re.DOTALL)
_SET_EVAL_MEMBER_RE = re.compile(r"<Member\b[^>]*>(.*?)</Member>", re.DOTALL)
_SET_EVAL_UNAME_RE = re.compile(r"<UName>(.*?)</UName>", re.DOTALL)
_SET_EVAL_FAULT_RE = re.compile(r"<faultstring>(.*?)</faultstring>", re.DOTALL)
_INCOMPLETE_RANKING_RESULT = "The ranking query returned an incomplete set. Narrow the report filters and retry."


def _xml_unescape(text: str) -> str:
    return (
        text.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")
    )


def _set_eval_from_clause(statement: str) -> str:
    """``FROM ...`` (with any WHERE slicer) of *statement*, without CELL PROPERTIES."""
    parsed = parse_mdx_statement(statement)
    start, end = parsed.from_where_span
    if start < 0 or end < start:
        raise ValueError("The statement has no FROM clause to evaluate a set against.")
    return statement[start:end].strip()


def _cube_context_statement(statement: str) -> str:
    """``SELECT {} ON 0 FROM <cube or subselect>``: *statement* without its slicer.

    Bug-10537: a set in a slicer is evaluated in the cube context (static set
    semantics), not against the slicer that is being replaced.
    """
    parsed = parse_mdx_statement(statement)
    start, end = parsed.from_clause_span
    if start < 0 or end < start:
        raise ValueError("The statement has no FROM clause to evaluate a set against.")
    from_clause = statement[start:end].strip()
    return f"SELECT {{}} ON 0 {from_clause}"


class _NestedExecuteFault(ValueError):
    """The nested Execute response and the fault text used by set evaluators."""

    def __init__(self, message: str, response: Response):
        super().__init__(message)
        self.response = response


class _IncompleteNestedExecute(_NestedExecuteFault, IncompleteMemberRead):
    """The nested statement was refused because its result was over the limit."""


def _governed_statement_executor(
    method_el: ET.Element, tenant_slug: str, jwt_token: str,
    session_id: str = "",
    *, calculation_context: str | None = None, defer_non_empty: bool = False,
    incomplete_result_message: str | None = None,
    resolve_axis_selections: bool = False,
):
    """Run a statement through this gateway's own Execute path.

    The statement is sent as the caller's own request would be -- same
    catalog, properties and credentials -- so persona, row security and
    translation are the ones every other query gets. Returns the response
    body; a refusal carries both the fault text and the original response.
    """
    async def execute(
        statement: str, *, member_bounds: MemberBoundsAnswer | None = None,
        calculation_context: str | None = calculation_context,
        rank_candidates: _RankCandidateRead | None = None,
        member_domain_probe: bool = False,
    ) -> str:
        addresses = _ordinary_measure_addresses.get()
        if addresses:
            wire_names = {name.lower(): address for name, address in addresses.items()}
            statement = rewrite_ordinary_measure_addresses(statement, wire_names, to_wire=True)
            if calculation_context is not None:
                calculation_context = rewrite_ordinary_measure_addresses(
                    calculation_context, wire_names, to_wire=True,
                )
        sub_el = copy.deepcopy(method_el)
        for el in sub_el.iter():
            if _tag_matches(el.tag, "Statement"):
                el.text = statement
                break
        with _internal_soap_response():
            resp = await _handle_execute(
                sub_el, tenant_slug, jwt_token, session_id, member_bounds=member_bounds,
                nested=True, calculation_context=calculation_context, defer_non_empty=defer_non_empty,
                resolve_axis_selections=resolve_axis_selections,
                member_domain_probe=member_domain_probe,
                incomplete_result_message=incomplete_result_message,
                rank_candidates=rank_candidates,
            )
        body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
        fault = _SET_EVAL_FAULT_RE.search(body)
        if fault or resp.status_code >= 400:
            message = _xml_unescape(fault.group(1)) if fault else f"HTTP {resp.status_code}"
            incomplete = incomplete_result_message is not None and message == incomplete_result_message
            raise (_IncompleteNestedExecute if incomplete else _NestedExecuteFault)(message, resp)
        return body

    return execute


def _governed_member_bounds(
    method_el: ET.Element, tenant_slug: str, jwt_token: str,
    session_id: str = "",
):
    """The first and last member value of a member statement (Bug-10941).

    The statement runs through this gateway's own Execute path with the
    caller's catalog, properties and credentials, exactly as
    every other nested statement; only its query is asked for the two values
    in place of the whole list. A refusal is raised as ValueError carrying the
    fault text.
    """
    execute = _governed_statement_executor(method_el, tenant_slug, jwt_token, session_id)

    async def bounds(statement: str) -> tuple[Any, Any]:
        answer = MemberBoundsAnswer()
        await execute(statement, member_bounds=answer)
        if not answer.answered:
            raise ValueError(
                "The first and last member can be read for one field of the model only."
            )
        return answer.first, answer.last

    return bounds


def _governed_set_evaluator(
    method_el: ET.Element,
    statement: str,
    tenant_slug: str,
    jwt_token: str,
    session_id: str = "",
    *,
    include_with_members: bool = False,
    incomplete_result_message: str | None = None,
    resolve_axis_selections: bool = False,
):
    """Evaluate a set through this gateway's own Execute path (Bug-9883).

    The set is sent as ``SELECT {<set>} ON 0 <FROM/WHERE of the statement>`` --
    exactly what a client would send -- with the caller's catalog, properties
    and credentials, so persona, row security and the set translation are the
    ones every other query gets. Returns Axis0's tuples in order, each as MDX
    text. A nested SOAP fault keeps its original response for the caller.
    """
    execute = _governed_statement_executor(
        method_el, tenant_slug, jwt_token, session_id,
        incomplete_result_message=incomplete_result_message,
        resolve_axis_selections=resolve_axis_selections,
    )

    async def evaluate(set_expr: str, exclude_empty: bool) -> list[str]:
        from_clause = _set_eval_from_clause(statement)
        if has_set_position_functions(from_clause):
            # Every evaluation carries this clause, so a position function in it
            # would be reduced again by each evaluation, without end.
            raise ValueError(
                "Head/Tail/Subset/Item/Count are supported on the axes and in "
                "calculated members, not inside the slicer (WHERE) or a subselect."
            )
        prefix = (
            _set_evaluation_measure_declarations(statement, parse_mdx_statement(statement), set_expr, from_clause)
            if include_with_members else ""
        )
        try:
            body = await execute(
                f"{prefix}SELECT {'NON EMPTY ' if exclude_empty else ''}"
                f"{{{set_expr}}} ON 0 {from_clause}"
            )
        except _NestedExecuteFault:
            raise
        except ValueError as exc:
            raise ValueError(
                f"The set {set_expr} could not be evaluated: {exc}"
            ) from exc
        axis = _SET_EVAL_AXIS0_RE.search(body)
        if not axis:
            return []
        tuples_xml = (
            _SET_EVAL_TUPLE_RE.findall(axis.group(1))
            or _SET_EVAL_MEMBER_RE.findall(axis.group(1))
        )
        out: list[str] = []
        for tup in tuples_xml:
            unames = [_xml_unescape(u) for u in _SET_EVAL_UNAME_RE.findall(tup)]
            if not unames:
                continue
            out.append(unames[0] if len(unames) == 1 else "(" + ", ".join(unames) + ")")
        return out

    return evaluate


_SET_EVAL_AXIS1_RE = re.compile(r'<Axis name="Axis1">(.*?)</Axis>', re.DOTALL)
# A self-closing nil value has no score. Its match must never consume the
# closing Value tag of a later cell.
_SET_EVAL_CELL_RE = re.compile(
    r'<Cell CellOrdinal="(\d+)">\s*<Value\b([^>]*)(?<!/)>(.*?)</Value>', re.DOTALL,
)
_SET_EVAL_TYPE_RE = re.compile(r'\btype\s*=\s*["\'](?:xsd:)?([^"\']+)["\']')
_SET_EVAL_PARENT_RE = re.compile(r"<PARENT_UNIQUE_NAME>(.*?)</PARENT_UNIQUE_NAME>", re.DOTALL)


def _set_eval_numeric_value(attributes: str, value: str) -> int | Decimal | float | None:
    if not value.strip():
        return None
    match = _SET_EVAL_TYPE_RE.search(attributes)
    kind = match.group(1).casefold() if match else ""
    try:
        if kind in {"long", "int", "integer", "short", "byte"}:
            return int(value)
        if kind == "decimal":
            return Decimal(value)
        if kind in {"double", "float"}:
            return float(value)
    except (ValueError, InvalidOperation, OverflowError):
        pass
    raise ValueError(f"A ranked-set measure returned an unsupported {kind or 'untyped'} numeric cell.")


def _governed_set_values(
    method_el: ET.Element,
    tenant_slug: str,
    jwt_token: str,
    session_id: str = "",
    *,
    include_with_members: bool = False,
    require_complete_result: bool = False,
    presence_only: bool = False,
    complete_rank_candidates: bool = False,
):
    """A set's members with one measure's value, through this gateway's own
    Execute path (Bug-12846: TopPercent, TopSum, Order).

    Sent as ``SELECT {<m>} ON 0, {<set>} DIMENSION PROPERTIES
    PARENT_UNIQUE_NAME ON 1 <FROM/WHERE of the statement>``; when the slicer
    already names that measure, the set alone is on axis 0. Returns
    ``[(member or tuple, value or None, parent unique name or None)]`` in the
    set's order. A presence-only read represents each nonempty cell by 1,
    including zero and nonnumeric values.
    """
    execute = _governed_statement_executor(
        method_el, tenant_slug, jwt_token, session_id,
        incomplete_result_message=_INCOMPLETE_RANKING_RESULT if require_complete_result else None,
    )

    async def values_of(
        statement: str, set_expr: str, measure: str,
    ) -> list[tuple[str, int | Decimal | float | None, str | None]]:
        parsed = parse_mdx_statement(statement)
        from_where = _set_eval_from_clause(statement)
        start, end = parsed.with_clause_span
        with_clause = statement[start:end].strip() + " " if include_with_members and start >= 0 else ""
        sliced = {
            tuple(p.strip("[]").casefold() for p in member.parts)
            for member in parsed.where_members
            if member.parts and member.parts[0].strip("[]").casefold() == "measures"
        }
        others = sliced - {tuple(p.casefold() for p in re.findall(r"\[([^\]]*)\]", measure))}
        if others:
            # The ranking measure is the cell's measure (Excel's Top 10 "by"
            # can name another measure than the one shown): it replaces the
            # slicer's measure.
            name = r"\s*\.\s*".join(rf"\[?{re.escape(p)}\]?" for p in next(iter(others)))
            replaced, count = re.subn(name, lambda _m: measure, from_where, flags=re.IGNORECASE)
            if len(others) > 1 or count != 1:
                raise ValueError(
                    f"The set is ranked by {measure} while the slicer names other measures."
                )
            from_where = replaced
        props = "DIMENSION PROPERTIES PARENT_UNIQUE_NAME"
        if sliced:
            query, axis_re = f"SELECT {{{set_expr}}} {props} ON 0 {from_where}", _SET_EVAL_AXIS0_RE
        else:
            query = f"SELECT {{{measure}}} ON 0, {{{set_expr}}} {props} ON 1 {from_where}"
            axis_re = _SET_EVAL_AXIS1_RE
        candidates = _RankCandidateRead(0 if sliced else 1) if complete_rank_candidates else None
        try:
            body = await execute(with_clause + query, rank_candidates=candidates)
        except _NestedExecuteFault:
            raise
        except ValueError as exc:
            raise ValueError(f"The set {set_expr} could not be ranked: {exc}") from exc
        axis = axis_re.search(body)
        if not axis:
            if candidates is not None and candidates.count != 0:
                raise ValueError("TopCount/BottomCount requires a complete member set in the ranking result.")
            return []
        if presence_only:
            cells = {
                int(ordinal): 1 for ordinal, cell in _CELL_XML_RE.findall(body)
                if _NON_NIL_VALUE_RE.search(cell)
            }
        else:
            cells = {
                int(ordinal): _set_eval_numeric_value(attributes, value)
                for ordinal, attributes, value in _SET_EVAL_CELL_RE.findall(body)
            }
        out: list[tuple[str, int | Decimal | float | None, str | None]] = []
        positions = (
            _SET_EVAL_TUPLE_RE.findall(axis.group(1))
            or _SET_EVAL_MEMBER_RE.findall(axis.group(1))
        )
        for index, tup in enumerate(positions):
            unames = [_xml_unescape(u) for u in _SET_EVAL_UNAME_RE.findall(tup)]
            if not unames:
                continue
            parents = _SET_EVAL_PARENT_RE.findall(tup)
            parent = _xml_unescape(parents[0]) if len(unames) == 1 and parents else None
            member = unames[0] if len(unames) == 1 else "(" + ", ".join(unames) + ")"
            out.append((member, cells.get(index), parent))
        if candidates is not None and candidates.count != len(out):
            raise ValueError("TopCount/BottomCount requires a complete member set in the ranking result.")
        return out

    return values_of


def _set_evaluation_measure_declarations(statement: str, parsed: ParsedMDX, *expressions: str) -> str:
    """Keep only the statement measures referenced by this auxiliary evaluation."""
    declared = {
        name.casefold(): member for member in parsed.with_members
        if (name := _mdx_measure_member_name(member.name))
    }
    if not declared:
        return ""
    from src.dax.mdx_calc_members import calculation_measure_dependencies

    _, reachable = calculation_measure_dependencies(
        {name: member.expression for name, member in declared.items()},
        [name for expression in expressions for name in _mdx_measure_refs_any_form(expression)],
    )
    declarations = [
        statement[member.span[0]:member.span[1]]
        for name, member in declared.items() if name in reachable
    ]
    return f"WITH {' '.join(declarations)} " if declarations else ""


def _governed_non_empty_evaluator(
    method_el: ET.Element,
    statement: str,
    tenant_slug: str,
    jwt_token: str,
    session_id: str = "",
):
    """Evaluate NonEmpty over a cross join of selections through governed Execute.

    With measures it is sent as ``SELECT {<measures>} ON 0, NON EMPTY {<set>}
    ON 1 <FROM/WHERE of the statement>``: the members of the set that have a
    value for at least one of the named measures, for this caller.

    With no measure named (Bug-10965) no measure is read: it is the member
    request ``SELECT NON EMPTY {<set>} ON 0 <FROM/WHERE of the statement>``,
    the members of the set that exist in the caller's model in that context.
    Nothing is chosen on the user's behalf.

    A selection of one member narrows its hierarchy to that member. A selection
    of several members stands beside the set on the axis, so each member is
    still checked on its own: a value of their total is not a value of one.
    """
    execute = _governed_statement_executor(
        method_el, tenant_slug, jwt_token, session_id,
        incomplete_result_message="NonEmpty requires complete member results.",
        resolve_axis_selections=True,
    )

    async def non_empty(
        set_expr: str, measures: list[str], selections: tuple[tuple[str, ...], ...],
    ) -> list[str]:
        parsed = parse_mdx_statement(statement)
        start, end = parsed.from_clause_span
        if start < 0 or end < start:
            raise ValueError("The statement has no FROM clause to evaluate a set against.")
        from_clause = statement[start:end].strip()
        slicer = statement[end:max(end, parsed.from_where_span[1])].strip()
        # The other selections narrow the cube the way a client's own filter
        # does: one subselect per hierarchy.
        for members in selections:
            if len(members) == 1:
                from_clause = f"FROM (SELECT {{{members[0]}}} ON COLUMNS {from_clause})"
        beside = [members for members in selections if len(members) > 1]
        checked = f"{{{set_expr}}}"
        if beside:
            crossed = ", ".join(f"{{{', '.join(members)}}}" for members in beside)
            checked = f"CrossJoin({checked}, {crossed})"
        prefix = _set_evaluation_measure_declarations(statement, parsed, *measures, set_expr, slicer)
        if measures:
            request = (
                f"SELECT {{{', '.join(measures)}}} ON 0, "
                f"NON EMPTY {checked} ON 1 {from_clause} {slicer}"
            )
            axis_re = _SET_EVAL_AXIS1_RE
        else:
            request = f"SELECT NON EMPTY {checked} ON 0 {from_clause} {slicer}"
            axis_re = _SET_EVAL_AXIS0_RE
        try:
            body = await execute(prefix + request.rstrip())
        except _NestedExecuteFault:
            raise
        except ValueError as exc:
            raise ValueError(
                f"NonEmpty({set_expr}) could not be evaluated: {exc}"
            ) from exc
        axis = axis_re.search(body)
        if not axis:
            return []
        tuples_xml = (
            _SET_EVAL_TUPLE_RE.findall(axis.group(1))
            or _SET_EVAL_MEMBER_RE.findall(axis.group(1))
        )
        out: dict[str, None] = {}
        for tup in tuples_xml:
            unames = [_xml_unescape(u) for u in _SET_EVAL_UNAME_RE.findall(tup)]
            unames = unames[:len(unames) - len(beside)]
            if unames:
                out[unames[0] if len(unames) == 1 else "(" + ", ".join(unames) + ")"] = None
        return list(out)

    return non_empty


def _is_cancel_command(method_el: ET.Element) -> bool:
    """True when the Execute Command is an XMLA <Cancel> (Bug-5436b).

    The Cancel command lives under ``Command`` and carries ConnectionID /
    SessionID / SPID children. We only need to recognise the element name
    here; the caller (``_handle_execute``) does the actual cancellation by
    looking up the target SessionId in ``_xmla_inflight_tasks`` (Bug-5888).
    The registered task is the whole Execute request before set expansion, so
    membership, subtotal and member re-queries are cancelled too. A session
    with no registered in-flight task still acknowledges success, since there
    is genuinely nothing left to cancel in that case.
    """
    for el in method_el.iter():
        if _tag_matches(el.tag, "Cancel"):
            return True
    return False


# Bug-5430: matches a DMV ``SELECT ... FROM $SYSTEM.TMSCHEMA_<table>`` and
# captures the table name. ``$SYSTEM`` may be bracket-quoted; whitespace is
# flexible. Case-insensitive.

# Bug-9766: Excel issues ``REFRESH CUBE [<cube>]`` as a DDL statement — not a
# SELECT — whenever it refreshes an OLAP PivotTable connection. It is not
# part of the MDX SELECT grammar, so the structured parser (the admission
# authority ahead of MDX->SQL translation) reports ``has_error`` for it and
# the Execute is refused as a SOAP fault. Since this gateway holds no
# persistent server-side cube cache to invalidate (every query is answered
# live against the source), REFRESH CUBE has nothing to do here beyond
# acknowledging success — matching the empty-handshake/Cancel precedent
# above. Left unhandled, EVERY Excel-initiated Refresh silently faults at
# this step: the visible grid keeps its last-good data (a plain refresh
# looks like it "worked"), but Excel's own member/schema caches are never
# actually refreshed, and a metadata-refreshing action fails outright with
# a generic "query did not run" error.


_SESSION_CUBE_DDL = re.compile(r"\s*CREATE\s+(?:GLOBAL\s+|SESSION\s+)?CUBE\b", re.IGNORECASE)


def _is_refresh_cube_statement(statement: str | None) -> bool:
    """True when the Execute statement is a ``REFRESH CUBE [...]`` DDL command."""
    if not statement:
        return False
    try:
        return is_refresh_cube_statement(statement)
    except MDXParserUnavailableError:
        return False


def _is_tmschema_dmv(statement: str | None) -> bool:
    """True when the Execute statement is a ``$SYSTEM.TMSCHEMA_*`` DMV query."""
    if not statement:
        return False
    return bool(_tmschema_table_name(statement))


def _tmschema_table_name(statement: str) -> str:
    """Extract the TMSCHEMA table name from a DMV statement (uppercased)."""
    try:
        from sqlglot import exp, parse_one
        from sqlglot.errors import ParseError, TokenError
    except ImportError:
        return ""
    try:
        query = parse_one(statement, read="tsql")
    except (ParseError, TokenError):
        return ""
    if not isinstance(query, exp.Select):
        return ""
    from_clause = query.args.get("from_")
    table = from_clause.this if from_clause is not None else None
    if not isinstance(table, exp.Table) or (table.db or "").casefold() != "$system":
        return ""
    name = table.name
    prefix = "TMSCHEMA_"
    if not name.casefold().startswith(prefix.casefold()):
        return ""
    suffix = name[len(prefix):]
    if not suffix or not suffix.isascii() or not all(
        char.isalpha() or char == "_" for char in suffix
    ):
        return ""
    return name.upper()


def _local_name(tag: str) -> str:
    """Strip XML namespace from a tag string."""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _tag_matches(el_tag: str, expected: str) -> bool:
    """Case-insensitive tag name comparison for XML parsing."""
    return _local_name(el_tag).upper() == expected.upper()


def _soap_response(inner_xml: str, session_id: str = "") -> Response:
    """
    Wrap the XMLA response in a SOAP envelope with an optional session header.
    - soap11env: prefix for SOAP namespace
    - tns: prefix for XMLA namespace
    - xs: prefix for XSD namespace
    - Session header with tns: prefix
    """
    # Bug-6069: the SessionId may be client-supplied (echoed from a <Session>
    # header). Emit it into the response envelope as a properly XML-escaped
    # attribute value so a crafted SessionId cannot inject markup / break out of
    # the attribute and forge SOAP structure. _escape_xml covers & < > and the
    # double-quote delimiter.
    header = (
        f'<soap11env:Header>'
        f'<tns:Session SessionId="{_escape_xml(session_id)}"/>'
        f'</soap11env:Header>'
        if session_id else ""
    )
    view_names = _session_view_names.get()
    if view_names is not None:
        inner_xml = view_names.response(inner_xml)
    addresses = _ordinary_measure_addresses.get()
    if addresses:
        wire_names = {
            measure_member_reference(name).lower(): measure_member_reference(address)
            for name, address in addresses.items()
        }
        inner_xml = session_cube_names.rewrite_response_member_names(
            inner_xml, lambda name: wire_names.get(name.lower(), name),
        )
    envelope = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        '<soap11env:Envelope'
        # Bug-10554: unprefixed answer elements (``<return>``) are XMLA
        # elements, as Analysis Services writes them. In no namespace MSOLAP
        # accepts them; the ADOMD.NET client Power BI uses refuses the response.
        ' xmlns="urn:schemas-microsoft-com:xml-analysis"'
        ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
        ' xmlns:soap11env="http://schemas.xmlsoap.org/soap/envelope/"'
        ' xmlns:tns="urn:schemas-microsoft-com:xml-analysis">'
        + header
        + "<soap11env:Body>"
        + inner_xml
        + "</soap11env:Body>"
        + "</soap11env:Envelope>"
    )

    uncompressed_body = envelope.encode("utf-8")
    body_bytes = uncompressed_body
    headers = {
        "Content-Type": _CONTENT_TYPE,
        "Connection": "keep-alive",
    }

    # Bug-5436b: gzip/deflate the response when the client advertised support
    # via Accept-Encoding and the payload is large enough to benefit. MSOLAP and
    # Power BI both send ``Accept-Encoding: gzip, deflate`` and transparently
    # decode the body. Identity (no/unknown encoding) is left untouched so the
    # plain-XML contract every existing client relies on is preserved.
    accept_encoding = _accept_encoding.get()
    encoding = _pick_content_encoding(accept_encoding or "")
    if encoding and len(body_bytes) >= _COMPRESS_MIN_BYTES:
        if encoding == "gzip":
            body_bytes = gzip.compress(body_bytes)
        else:  # deflate
            body_bytes = zlib.compress(body_bytes)
        headers["Content-Encoding"] = encoding
        # Caches/proxies must not serve a gzip body to an identity-only client.
        headers["Vary"] = "Accept-Encoding"

    query_ceiling = _query_byte_ceiling()
    if (query_ceiling > 0 and len(uncompressed_body) > query_ceiling) or (
        accept_encoding is not None and len(body_bytes) > _xmla_transport_response_byte_limit()
    ):
        return _soap_fault(
            "The XMLA response exceeds the configured response byte ceiling. "
            "Narrow the pivot by filtering or removing row fields and try again.",
            "Client",
        )

    xmla_capture.capture("response", uncompressed_body, session_id)
    headers["Content-Length"] = str(len(body_bytes))
    return Response(
        content=body_bytes,
        status_code=200,
        headers=headers,
    )


def _extract_session_action(root: ET.Element) -> str:
    """
    Return the session ID to echo in the SOAP response header.
    - BeginSession → generate and return a new UUID.
    - Session (existing session) → echo back the same SessionId.
    - Neither → return empty string (no Session header in response).
    MSOLAP requires the SessionId to be echoed in every response once a
    session has been established.
    """
    for el in root.iter():
        ln = _local_name(el.tag)
        if ln == "BeginSession":
            return str(uuid.uuid4())
        if ln in {"Session", "EndSession"}:
            sid = el.get("SessionId", "")
            if sid:
                return sid
    return ""


def _ends_session(root: ET.Element) -> bool:
    return any(_local_name(element.tag) == "EndSession" for element in root.iter())


def _reply_session_id(root: ET.Element, session_id: str) -> str:
    """The session a reply names: none for EndSession.

    The session ends with this request (its state is deleted in the endpoint's
    ``finally``), so the reply carries no Session header, as before EndSession
    was admitted as a session request. Echoing the ended session made Excel
    report the preceding refusal without the server's message.
    """
    return "" if _ends_session(root) else session_id


def _parse_restrictions(method_el: ET.Element) -> dict[str, list[str]]:
    """Parse Restrictions/RestrictionList from a DISCOVER request into a dict."""
    result: dict[str, list[str]] = {}
    for el in method_el.iter():
        if _tag_matches(el.tag, "RestrictionList"):
            for child in el:
                col_name = _local_name(child.tag)
                value_els = [c for c in child if _tag_matches(c.tag, "Value")]
                if value_els:
                    result[col_name] = [(v.text or "").strip() for v in value_els]
                else:
                    text = (child.text or "").strip()
                    if text:
                        result[col_name] = [text]
            break
    return result


# The XMLA fault detail SSAS emits. MSOLAP (and therefore Excel's error
# dialog) reads the message from ``Error/@Description`` in this namespace; a
# bare SOAP ``faultstring`` is ignored and Excel shows its generic "The query
# did not run" instead (owner's KPI review, 2026-09-04). One generic code is
# used because the client only displays the description.
# SSAS fault codes. The faultcode is ``XMLAnalysisError.<hex>`` unqualified,
# as SSAS emits it; with a plain SOAP ``Client``/``Server`` code MSOLAP treated
# the fault as a transport failure ("we could not get data from the external
# source") even with the detail present. Client faults use the general query
# error (0xc10e0002), server faults the internal error (0xc1010000).
_XMLA_FAULT_CODES = {
    "Client": ("XMLAnalysisError.0xc10e0002", "3238985730"),
    "Server": ("XMLAnalysisError.0xc1010000", "3238658048"),
}
XMLA_CLIENT_FAULT_CODE = _XMLA_FAULT_CODES["Client"][0]
XMLA_SERVER_FAULT_CODE = _XMLA_FAULT_CODES["Server"][0]


def _soap_fault(
    message: str,
    fault_code: str = "Server",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    text = _escape_xml(message)
    code, error_code = _XMLA_FAULT_CODES.get(fault_code, _XMLA_FAULT_CODES["Server"])
    # The Fault subtree carries the SOAP namespace as its default namespace,
    # exactly as the SSAS capture does; the Error element inherits it.
    envelope = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        '<soap11env:Envelope xmlns:soap11env="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap11env:Body>"
        '<soap11env:Fault xmlns="http://schemas.xmlsoap.org/soap/envelope/">'
        f"<faultcode>{code}</faultcode>"
        f"<faultstring>{text}</faultstring>"
        "<detail>"
        f'<Error ErrorCode="{error_code}" Description="{text}" '
        'Source="Tessallite XMLA Gateway" HelpFile=""/>'
        "</detail>"
        "</soap11env:Fault>"
        "</soap11env:Body>"
        "</soap11env:Envelope>"
    )
    # A fault is a final response too; an uncaptured fault hid Bug-11501.
    xmla_capture.capture("response", envelope.encode("utf-8"))
    return Response(
        content=envelope,
        media_type=_CONTENT_TYPE,
        status_code=status_code,
        headers=headers,
    )


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
