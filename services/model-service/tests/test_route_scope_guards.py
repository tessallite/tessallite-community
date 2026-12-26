"""Route-scope guards for model-service (Bug-8588, Bug-8880/8883, Bug-8931).

Every MOUNTED route is enumerated from the real app and analysed from source by
``shared/tests/route_scope_contract.py`` (see its docstring for the evidence
shapes). Three properties, each failing closed:

* Bug-8588: a route that addresses a project reaches a terminal project-binding
  primitive with its own project parameter (authentication alone certifies
  nothing).
* Bug-8880 / Bug-8883: every path segment below the project is BOUND to it -
  the query that reaches it is constrained by an already-bound parameter -
  not merely declared in the signature.
* Bug-8931: every UUID-typed request-body field is bound the same way, or has
  a reviewed treatment below. A new handler or field that is neither fails.

The synthetic tests at the end prove each guard fails on the shape it exists
to catch (an unbound handler, an authentication-only route, an unscoped body
FK, a BOM or unparseable source, an opaque body annotation).
"""
from __future__ import annotations

import importlib.util
import sys
import textwrap
import uuid
from typing import Optional

import pytest
from fastapi import Depends, FastAPI
from pydantic import BaseModel

from shared.tests import route_scope_contract as contract
from tests.route_scope_config import PROJECTLESS_TERMINALS, make_analyzer

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def routes(registered_app):
    return contract.iter_api_routes(registered_app.routes)


@pytest.fixture(scope="module")
def analyzer():
    return make_analyzer()


# ---------------------------------------------------------------------------
# Bug-8588 - route authorization
# ---------------------------------------------------------------------------


def addresses_project(route) -> bool:
    """Path segment, off-marker path parameter, query, header or cookie."""
    if "/projects/" in route.path:
        return True
    return any(
        "project" in name.lower() and loc != "body"
        for name, loc in contract.request_params(route).items()
    )


# Reviewed routes mounted under ``/projects/`` that take no project at all.
# Each must stay free of project parameters; a stale entry fails.
_TENANT_LEVEL_ROUTES: dict[str, str] = {
    "src.api.projects:get_source_lock": (
        "reads only the caller's own tenant id; no project is accepted or read"
    ),
    "src.api.projects:list_chat_projects": (
        "lists the caller's own visible projects, as the project list does; "
        "no project is accepted"
    ),
}


def is_certified(ev, route) -> bool:
    bound = contract.route_bound_parameters(ev, route)
    for terminal, params in ev.terminal_params.items():
        if terminal in PROJECTLESS_TERMINALS:
            return True
        if params & bound:
            return True
    return False


def test_bug_8588_every_project_route_reaches_a_binding_terminal(routes, analyzer):
    tenant_level = [r for r in routes if contract.endpoint_identity(r) in _TENANT_LEVEL_ROUTES]
    stale = set(_TENANT_LEVEL_ROUTES) - {contract.endpoint_identity(r) for r in tenant_level}
    assert not stale, f"tenant-level entries that match no mounted route: {sorted(stale)}"
    takes_project = [
        contract.route_key(r) for r in tenant_level
        if any("project" in name.lower() for name in contract.request_params(r))
    ]
    assert not takes_project, f"tenant-level routes that accept a project: {takes_project}"
    addressed = [r for r in routes if addresses_project(r) and r not in tenant_level]
    assert len(addressed) >= 350, f"route enumeration collapsed: {len(addressed)}"
    uncertified = [
        f"{contract.route_key(r)} -> {contract.endpoint_identity(r)}"
        for r in addressed
        if not is_certified(contract.route_evidence(analyzer, r), r)
    ]
    assert not uncertified, (
        "routes that address a project but never reach a project-binding "
        "terminal with that project (Bug-8588):\n" + "\n".join(uncertified)
    )


# ---------------------------------------------------------------------------
# Bug-8880 / Bug-8883 - chain binding
# ---------------------------------------------------------------------------

# Reviewed path segments whose proof is outside the analyser's recognised
# shapes. Each entry applies only to its named handler.
_TABLE_SOURCE_FILTER = (
    "_get_scoped_table selects the table by id, bound model and source_id "
    "together, so any other source finds no table"
)
_UNBOUND_SEGMENT_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("src.api.tables:get_table", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.tables:update_table", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.tables:delete_table", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.tables:analyze_table_endpoint", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.tables:rename_preview", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.tables:apply_classification", "source_id"): _TABLE_SOURCE_FILTER,
    ("src.api.measures:get_drill_through_set_enriched", "measure_id"): (
        "_measure_catalogue finds the id only in the published measures of the "
        "path-scoped model that the caller's surface admits, else 404"
    ),
    ("src.api.definition_resolve:resolve_definition", "model_id"): (
        "forwards the path model and project to the governed measure, dimension "
        "and KPI readers through the scope dictionary"
    ),
    ("src.api.saved_queries:get_saved_query", "query_id"): (
        "_load_visible_query selects by query_id and the path-scoped model.id"
    ),
    ("src.api.saved_queries:update_saved_query", "query_id"): (
        "_load_visible_query selects by query_id and the path-scoped model.id"
    ),
    ("src.api.saved_queries:delete_saved_query", "query_id"): (
        "_load_visible_query selects by query_id and the path-scoped model.id"
    ),
    ("src.api.pivot_views:update_pivot_view", "view_id"): (
        "_load_visible_view selects by view_id and the path-scoped model.id"
    ),
    ("src.api.pivot_views:delete_pivot_view", "view_id"): (
        "_load_visible_view selects by view_id and the path-scoped model.id"
    ),
    ("src.api.named_sets:get_named_set", "named_set_id"): (
        "_load_visible_named_set compares ns.model_id with the path-scoped "
        "model.id, or finds the id only in the catalogue selected by that model"
    ),
    ("src.api.named_sets:preview_named_set", "named_set_id"): (
        "_load_visible_named_set compares ns.model_id with the path-scoped "
        "model.id, or finds the id only in the catalogue selected by that model"
    ),
    ("src.api.named_sets:list_named_set_versions", "named_set_id"): (
        "_load_visible_named_set compares ns.model_id with the path-scoped "
        "model.id, or finds the id only in the catalogue selected by that model"
    ),
    ("src.api.named_sets:report_named_set_usage", "named_set_id"): (
        "_admit_named_set_usage compares ns.model_id with the path-scoped "
        "model.id, or admits through _load_visible_named_set"
    ),
    ("src.api.named_sets:list_named_set_usage", "named_set_id"): (
        "_admit_named_set_usage compares ns.model_id with the path-scoped "
        "model.id, or admits through _load_visible_named_set"
    ),
    ("src.api.tables:list_tables", "source_id"): (
        "a filter inside the bound model: the query also constrains "
        "ModelTable.model_id, so no row of another model can be returned"
    ),
    ("src.api.project_settings:write_project_setting", "key"): (
        "a setting NAME validated against the registry; the write is keyed "
        "by the bound project_id"
    ),
    ("src.api.model_settings:write_model_setting", "key"): (
        "a setting NAME validated against the registry; the write is keyed "
        "by the bound model_id"
    ),
    ("src.api.versions:git_diff", "sha1"): (
        "a commit hash resolved inside the bound model's own repository path"
    ),
    ("src.api.versions:git_diff", "sha2"): (
        "a commit hash resolved inside the bound model's own repository path"
    ),
}


def test_bug_8880_every_path_segment_is_bound_to_the_project(routes, analyzer):
    project_routes = [r for r in routes if "project_id" in contract.path_params(r)]
    assert len(project_routes) >= 350, f"route enumeration collapsed: {len(project_routes)}"
    shapes = {tuple(contract.path_params(r)) for r in project_routes}
    assert len(shapes) >= 40, "nested route shapes are not being enumerated"
    unbound, used = [], set()
    for route in project_routes:
        ev = contract.route_evidence(analyzer, route)
        bound = contract.route_bound_parameters(ev, route)
        ident = contract.endpoint_identity(route)
        for seg in contract.path_params(route):
            if seg in bound:
                continue
            if (ident, seg) in _UNBOUND_SEGMENT_EXEMPTIONS:
                used.add((ident, seg))
                continue
            unbound.append(f"{contract.route_key(route)} [{seg}] -> {ident}")
    assert not unbound, (
        "path segments no code binds to the project (Bug-8880):\n" + "\n".join(unbound)
    )
    stale = set(_UNBOUND_SEGMENT_EXEMPTIONS) - used
    assert not stale, f"exemptions that no longer match an unbound segment: {sorted(stale)}"


def test_bug_8883_every_api_source_parses_with_utf8_sig():
    """Two API modules carry a BOM; the analyser reads utf-8-sig and fails
    closed on anything it cannot parse."""
    files = sorted(contract.service_src("model-service").joinpath("api").glob("*.py"))
    assert len(files) >= 80
    for path in files:
        contract.parse_source_file(path)  # raises ContractError


# ---------------------------------------------------------------------------
# Bug-8931 - body foreign keys
# ---------------------------------------------------------------------------

# Reviewed body UUID fields the analyser cannot prove on its own. Keyed by
# (handler identity, field path); each reason names where ownership is proven.
_BODY_FIELD_TREATMENTS: dict[tuple[str, str], str] = {
    ("src.api.glossary:create_entry", "body.target_id"):
        "_validate_attachment_target binds the legacy target to the path model before any attachment write",
    ("src.api.glossary:create_entry", "body.attachments.target_id"):
        "each declared attachment goes through _validate_attachment_target before any attachment write",
    ("src.api.definition_resolve:resolve_definition", "body.fact_group_id"):
        "forwarded to requested_query_scope -> bound_field_surface; the router binds the group to the model",
    ("src.api.definition_resolve:resolve_definition", "body.model_personas.keys"):
        "forwarded to the catalogue field-surface owner; the router resolves each model in the caller's project",
    ("src.api.definition_resolve:resolve_definition", "body.model_personas.values"):
        "forwarded to the field-surface owner; the router binds each persona to its selected model",
    ("src.api.definition_resolve:resolve_definition", "body.model_fact_groups.keys"):
        "forwarded to the catalogue field-surface owner; the router resolves each model in the caller's project",
    ("src.api.definition_resolve:resolve_definition", "body.model_fact_groups.values"):
        "forwarded to the field-surface owner; the router binds each fact group to its selected model",
    ("src.api.system_log_ingest:ingest_logs", "batch.items.id"):
        "a client-generated log id, not a reference to any stored row",
    ("src.api.hierarchies:reorder_hierarchy_levels", "body.level_ids_in_order"):
        "must equal the id set of the bound hierarchy's own levels, else 422",
    ("src.api.hierarchies:batch_create_date_hierarchies", "body.column_ids"):
        "only a filter over the bound model's own unassigned date columns",
    ("src.api.dimensions:update_dimension", "body.source_column_id"):
        "refused with 422; the column is remapped via resolve_column instead",
    ("src.api.conformed_dimensions:update_conformed_dimension", "body.bindings.dimension_id"):
        "each binding goes through _validate_binding -> ensure_ref_in_model",
    ("src.api.conformed_dimensions:update_conformed_dimension", "body.bindings.fact_group_id"):
        "each binding goes through _validate_binding -> ensure_ref_in_model",
    ("src.api.conformed_dimensions:update_conformed_dimension_binding", "body.dimension_id"):
        "merged payload goes through _validate_binding -> ensure_ref_in_model",
    ("src.api.conformed_dimensions:update_conformed_dimension_binding", "body.fact_group_id"):
        "merged payload goes through _validate_binding -> ensure_ref_in_model",
    ("src.api.fact_groups:create_fact_group", "body.table_bindings.model_table_id"):
        "_prepare_bindings loads the ids through the project+model-scoped _model_table_map",
    ("src.api.fact_groups:update_fact_group", "body.table_bindings.model_table_id"):
        "_prepare_bindings loads the ids through the project+model-scoped _model_table_map",
    ("src.api.dimensions:bulk_rename_attributes", "body.renames.id"):
        "each id is loaded and compared with the bound model before renaming",
    ("src.api.personas:create_persona", "body.included_dimension_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.personas:create_persona", "body.included_hierarchy_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.personas:create_persona", "body.included_measure_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.personas:update_persona", "body.included_dimension_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.personas:update_persona", "body.included_hierarchy_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.personas:update_persona", "body.included_measure_ids"):
        "_validate_persona_scope requires every id to exist in the bound model",
    ("src.api.table_preview:profile_registered_tables", "body.table_ids"):
        "not persisted; forwarded with the bound model_id to the query router, which loads each table "
        "only within the authorised path model, else 404",
    ("src.api.row_security:simulate_as_user", "body.persona_id"):
        "not persisted; forwarded with the bound model_id to the query router, which owns persona binding",
    ("src.api.scheduler_config:upsert_scheduler_config", "body.llm_config_id"):
        "ensure_ref_in_project in a loop over both LLM-config fields",
    ("src.api.scheduler_config:upsert_scheduler_config", "body.glossary_llm_config_id"):
        "ensure_ref_in_project in a loop over both LLM-config fields",
    ("src.api.translations:bulk_upsert_translations", "body.translations.entity_id"):
        "_validate_translation_target resolves each id inside the bound model",
    ("src.api.translations:bootstrap_translations", "body.fields.entity_id"):
        "only selects among the texts read from the bound model",
    ("src.api.import_export:import_model", "body.target_project_id"):
        "must equal the path project_id, else 400",
    ("src.api.group_mappings:create_group_mapping", "body.project_id"):
        "tenant-admin-only mapping of an IdP group to a project in the admin's own tenant",
    ("src.api.impact_analysis:query_impact", "body.target.object_id"):
        "read-only lookup inside the bound model's snapshot; an unknown id finds nothing",
    # Bug-10504: the one-transaction apply delegates every step to the helpers
    # the per-object routes use; each helper proves ownership itself.
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.join.left_table_id"):
        "create_model_join resolves only source-verified columns in the path model and project",
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.join.right_table_id"):
        "create_model_join resolves only source-verified columns in the path model and project",
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.table_bindings.model_table_id"):
        "fact-group create/update bind through ensure_refs_in_model (path model)",
    # The replay applies the dimension edit through the helpers the dimension
    # routes use, in the same transaction as the calendar join.
    ("src.api.calendar:replay_calendar_association", "body.dimension.id"):
        "update/delete_dimension_in_session load the dimension through scoped_select(path model), else 404",
    ("src.api.calendar:replay_calendar_association", "body.dimension.data.source_table_id"):
        "create/update_dimension_in_session -> resolve_column(model_id, project_id)",
    ("src.api.calendar:replay_calendar_association", "body.dimension.data.user_defined_attribute_id"):
        "create/update_dimension_in_session -> ensure_ref_in_model(UserDefinedAttribute, path model)",
    ("src.api.calendar:replay_calendar_association", "body.dimension.data.source_column_id"):
        "refused with 422 by update_dimension_in_session; the column is remapped via resolve_column",
    ("src.api.calendar:replay_calendar_association", "body.undo.created_alias_id"):
        "must equal the right table of the join loaded through scoped_select(path model), else 409",
    ("src.api.named_sets:update_named_set", "body.certification_replay.published.version_id"):
        "must equal the version of the named set's current publication in the path model, else 409",
    ("src.api.kpis:evaluate_adhoc", "body.edit.changes.parent_kpi_id"):
        "never read; the edit preview takes only definition, target and evaluation-setting fields",
    ("src.api.definition_resolve:resolve_definition", "body.persona_id"):
        "forwarded to the governed field readers, which bind the persona to the path model",
    ("src.api.calendar:restore_deleted_calendar", "body.recovery_token"):
        "the recovery lookup requires the token, path model, path source, actor and a current expiry",
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.confirmed_binding_ids"):
        "compared with the bindings delete_fact_group_row loads for the group in the path model; never looked up",
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.join.key_pairs.left.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.fact_group_assistant:apply_fact_group_assistant_option", "body.operations.join.key_pairs.right.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.joins:create_join", "body.key_pairs.left.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.joins:create_join", "body.key_pairs.right.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.joins:update_join", "body.key_pairs.left.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.joins:update_join", "body.key_pairs.right.id"):
        "_key_pair_reads resolves each key in a graph of the path model and project's own columns, else 422",
    ("src.api.measures:update_drill_through_set", "body.detail_columns"):
        "_validate_detail_columns loads the ids through scoped_select(path model and project), else 400",
    ("src.api.measures:update_drill_through_set", "body.joined_dimension_ids"):
        "_validate_joined_dimensions loads the ids through scoped_select(path model and project), else 400",
    ("src.api.measures:update_drill_through_set", "body.source_join_path"):
        "_validate_join_path loads the ids through scoped_select(path model and project), else 400",
    ("src.api.kpis:create_kpi", "body.composition_recovery.child_ids"):
        "_recover_composition loads the children by the new KPI's model and checks the signed membership, else 409",
    ("src.api.refresh:upsert_refresh_policy", "body.expected_policy.id"):
        "compared with the policy of the scoped aggregate, else 409; never looked up",
    ("src.api.refresh:upsert_refresh_policy", "body.incremental_column_id"):
        "must be one of incremental_options' columns, all read from the scoped aggregate's model, else 422",
    ("src.api.import_export:import_model", "body.connections_required.id"):
        "an id inside the bundle; it only looks up the connector type the bundle recorded",
    ("src.api.yaml_export:import_project_yaml", "connection_id"):
        "must be one of the path project's connections, else 422",
    ("src.api.named_sets:restore_deleted_named_set", "body.recovery_token"):
        "the recovery lookup requires the token, path model, actor and a current expiry",
    ("src.api.glossary:set_public_glossary_policy", "body.persona_id"):
        "must match an eligible persona from _public_glossary_settings for the path model",
    ("src.api.glossary:set_public_glossary_policy", "body.standalone_clearances.keys"):
        "each key and digest must match _public_glossary_settings for the path model's deployed entries",
    # A user belongs to the tenant, not to a project or model.
    ("src.api.auth:bootstrap_user", "body.persona_ids"):
        "refused with 422; a new tenant has no personas",
    ("src.api.auth:create_user", "body.persona_ids"):
        "tenant-admin-only; replace_user_personas loads each new id in the admin's own tenant, else 409",
    ("src.api.auth:update_user", "body.persona_ids"):
        "tenant-admin-only; replace_user_personas loads each new id in the admin's own tenant, else 409",
}
# import_model_hierarchies: the hierarchy / level ids in the payload are never
# used (rows are created fresh under the path model), every attribute reference
# is checked by the shared hierarchy attribute owner, and the ``measures`` list is not read.
_IMPORT_HIERARCHIES = "src.api.export:import_model_hierarchies"
_IMPORT_KEY_ATTRS = {"body.hierarchies.levels.key_attribute_id", "body.hierarchies.levels.attributes.attribute_id"}


def _treatment(ident: str, path: str) -> Optional[str]:
    if (ident, path) in _BODY_FIELD_TREATMENTS:
        return _BODY_FIELD_TREATMENTS[(ident, path)]
    if ident == _IMPORT_HIERARCHIES:
        if path in _IMPORT_KEY_ATTRS:
            return "checked by _resolve_attribute / _checked_level_attributes against the path model"
        if path.startswith(("body.hierarchies.", "body.measures.")):
            return "payload identity or unread field; rows are created under the path model"
    return None


def test_bug_8931_every_uuid_body_field_is_bound_or_reviewed(routes, analyzer):
    total, unscoped, used = 0, [], set()
    for route in routes:
        fields = contract.route_body_uuid_fields(route)  # ContractError on opaque shapes
        if not fields:
            continue
        ev = contract.route_evidence(analyzer, route)
        bound = (
            contract.route_bound_parameters(ev, route)
            if "project_id" in contract.request_params(route) else set()
        )
        ident = contract.endpoint_identity(route)
        for path in fields:
            total += 1
            if path in bound:
                continue
            if _treatment(ident, path) is not None:
                used.add((ident, path))
                continue
            unscoped.append(f"{contract.route_key(route)} {path} -> {ident}")
    assert total >= 120, f"body-field enumeration collapsed: {total}"
    assert not unscoped, (
        "UUID body fields no code binds to the path project/model and no review "
        "covers (Bug-8931) - call a _scope body-FK helper or record the "
        "treatment:\n" + "\n".join(unscoped)
    )
    stale = {k for k in _BODY_FIELD_TREATMENTS if k not in used}
    assert not stale, f"treatments that no longer match an unbound field: {sorted(stale)}"


def test_bug_8931_nested_body_fields_are_enumerated(routes):
    by_ident = {contract.endpoint_identity(r): contract.route_body_uuid_fields(r) for r in routes}
    assert "body.table_bindings.model_table_id" in by_ident["src.api.fact_groups:create_fact_group"]
    assert "body.hierarchies.levels.attributes.attribute_id" in by_ident[_IMPORT_HIERARCHIES]
    assert "body.column_ids" in by_ident["src.api.data_tags:create_tag"]


# ---------------------------------------------------------------------------
# The guards fail on the shapes they exist to catch
# ---------------------------------------------------------------------------

_SYNTHETIC = '''
from uuid import UUID
from typing import Optional
from fastapi import Depends, FastAPI
from pydantic import BaseModel
from shared.db.models import Model, Join, Measure
from src.api._scope import ensure_model_in_project, ensure_ref_in_model
from src.auth.middleware import get_current_user
from src.auth.rbac import require_role

app = FastAPI()


class Body(BaseModel):
    measure_id: Optional[UUID] = None


@app.get("/projects/{project_id}/models/{model_id}/unbound", dependencies=[require_role("viewer")])
async def unbound(project_id: UUID, model_id: UUID, db=None):
    return await db.get(Model, model_id)          # accepts both, relates neither


@app.get("/projects/{project_id}/models/{model_id}/canonical", dependencies=[require_role("viewer")])
async def canonical(project_id: UUID, model_id: UUID, db=None):
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)


async def _get_model(db, project_id, model_id):
    m = await db.get(Model, model_id)
    if m is None or m.project_id != project_id:
        raise LookupError
    return m


@app.get("/projects/{project_id}/models/{model_id}/private", dependencies=[require_role("viewer")])
async def private(project_id: UUID, model_id: UUID, db=None):
    await _get_model(db, project_id, model_id)


@app.get("/projects/{project_id}/models/{model_id}/inline", dependencies=[require_role("viewer")])
async def inline(project_id: UUID, model_id: UUID, db=None):
    model = await db.get(Model, model_id)
    if model is None or model.project_id != project_id:
        raise LookupError


@app.get("/projects/{project_id}/models/{model_id}/joins/{join_id}", dependencies=[require_role("viewer")])
async def join_unscoped(project_id: UUID, model_id: UUID, join_id: UUID, db=None):
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    return await db.get(Join, join_id)            # the join is never related to the model


@app.get("/projects/{project_id}/models/{model_id}/joins2/{join_id}", dependencies=[require_role("viewer")])
async def join_scoped(project_id: UUID, model_id: UUID, join_id: UUID, db=None):
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    row = await db.get(Join, join_id)
    if row is None or row.model_id != model_id:
        raise LookupError


@app.get("/projects/{project_id}/authn-only")
async def authn_only(project_id: UUID, current_user=Depends(get_current_user)):
    return project_id


@app.post("/projects/{project_id}/models/{model_id}/fk-unscoped", dependencies=[require_role("modeler")])
async def fk_unscoped(project_id: UUID, model_id: UUID, body: Body, db=None):
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    return body.measure_id


@app.post("/projects/{project_id}/models/{model_id}/fk-scoped", dependencies=[require_role("modeler")])
async def fk_scoped(project_id: UUID, model_id: UUID, body: Body, db=None):
    await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
    raw = body.model_dump(exclude_unset=True)
    updates = raw.copy()
    await ensure_ref_in_model(db, Measure, ref_id=updates.get("measure_id"), model_id=model_id,
                              project_id=project_id, field_name="measure_id")
'''


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory):
    root = tmp_path_factory.mktemp("route_scope_synthetic")
    path = root / "synthetic_routes.py"
    # A BOM on purpose: a naive ast.parse fails on it (Bug-8883).
    path.write_text("﻿" + textwrap.dedent(_SYNTHETIC), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("synthetic_routes_8880", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    analyzer = make_analyzer(extra_roots=(root,))
    by_name = {r.endpoint.__name__: r for r in contract.iter_api_routes(module.app.routes)}
    yield analyzer, by_name
    sys.modules.pop(spec.name, None)


def _unbound(synthetic, name):
    analyzer, routes = synthetic
    route = routes[name]
    ev = contract.route_evidence(analyzer, route)
    bound = contract.route_bound_parameters(ev, route)
    wanted = contract.path_params(route) + contract.route_body_uuid_fields(route)
    return [p for p in wanted if p not in bound]


def test_bug_8880_a_handler_that_accepts_but_never_relates_ids_is_unbound(synthetic):
    assert _unbound(synthetic, "unbound") == ["model_id"]
    assert _unbound(synthetic, "join_unscoped") == ["join_id"]


@pytest.mark.parametrize("name", ["canonical", "private", "inline", "join_scoped"])
def test_bug_8883_scope_idioms_are_recognised_by_what_they_do(synthetic, name):
    assert _unbound(synthetic, name) == []


def test_bug_8588_authentication_alone_is_not_certified(synthetic):
    analyzer, routes = synthetic
    assert not is_certified(contract.route_evidence(analyzer, routes["authn_only"]), routes["authn_only"])
    assert is_certified(contract.route_evidence(analyzer, routes["canonical"]), routes["canonical"])


def test_bug_8931_an_unscoped_body_fk_is_reported(synthetic):
    assert _unbound(synthetic, "fk_unscoped") == ["body.measure_id"]
    assert _unbound(synthetic, "fk_scoped") == []


def test_bug_8883_unparseable_source_fails_closed(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(contract.ContractError):
        contract.parse_source_file(bad)


def test_bug_8931_opaque_body_annotation_fails_closed():
    class Opaque:
        pass

    class Body(BaseModel):
        model_config = {"arbitrary_types_allowed": True}
        thing: Opaque

    with pytest.raises(contract.ContractError):
        contract.uuid_body_fields(Body, "body")
    with pytest.raises(contract.ContractError):
        contract.uuid_body_fields(dict[str, Opaque], "body")


def test_uuid_mapping_keys_and_nested_values_are_enumerated():
    class Selection(BaseModel):
        persona_id: uuid.UUID

    assert contract.uuid_body_fields(dict[uuid.UUID, Selection], "body") == [
        "body.keys", "body.values.persona_id",
    ]
    assert contract.uuid_body_fields(dict[str, uuid.UUID], "body") == ["body.values"]


def test_unrecognised_route_object_fails_closed():
    with pytest.raises(contract.ContractError):
        contract.iter_api_routes([object()])
