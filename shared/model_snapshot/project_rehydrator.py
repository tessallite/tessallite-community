"""Project-level import rehydrator.

Imports a ProjectBundle into the target tenant, creating or replacing a
project with all its children. Runs inside a single DB transaction --
the caller's session must NOT commit until this function returns.

See docs/architecture/architecture_project-import-export.md for the
full import flow specification.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import logging
import uuid
from typing import Any, Optional
from uuid import UUID

from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.catalog_naming import refuse_catalog_separator
from shared.config.source_db import seed_new_connection_cost_cap
from shared.auth import authority_fence
from shared.auth.identity import (
    canonical_user_identity,
    is_service_identity,
    user_identity_matches,
)
from shared.auth.jit_defaults import load_jit_default_roles, lock_jit_default_import
from shared.db.models import (
    AgentConversation,
    AgentJudgeRubric,
    AgentWebhookDlq,
    AggregateDefinition,
    ConformedDimension,
    LLMProviderConfig,
    LocalUser,
    Model,
    PocketDefinition,
    Project,
    ProjectAgentConfig,
    ProjectAgentModel,
    ProjectAgentModelContext,
    ProjectConnection,
    ProjectCrossModelRecipe,
    ProjectSetting,
    QueryLog,
    QueryMissLog,
    RouteLog,
    UserAccessBinding,
)
from shared.artifact_target_binding import (
    connection_routing_fingerprint,
    freeze_target_execution_connection,
    invalidate_artifacts_for_connection,
)
from shared.physical_cleanup import PhysicalCleanupIdentityError
from shared.model_snapshot.cascade_delete import delete_model_cascade
from shared.model_snapshot.importer import (
    _collect_pks,
    _rewrite_node,
    prepare_snapshot_for_import,
)
from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
    normalize_import_warnings,
)
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.dry_run_write_fence import dry_run_write_fence
from shared.schemas.connection_type import normalize_connection_type
from shared.model_snapshot.rehydrator import (
    AggregateNotImported,
    ModelImportError,
    append_authentic_import_version,
    insert_model_versions,
    lock_destination_connectors,
    refuse_connector_type_rebind,
    rehydrate_into_live,
    reject_retired_snapshot_fields,
    SnapshotSchemaError,
    version_snapshot_problem,
    validate_pocket_import_fields,
)
from shared.model_snapshot.preflight import (
    validate_snapshot_structure,
    validate_snapshot_values,
    validate_snapshot_variant_eligibility,
)
from shared.model_snapshot.import_contracts import ProjectImportError, sanitise_imported_config
from shared.model_snapshot.project_settings import (
    portable_git_remote_value,
    project_import_jit_default_role,
    validate_project_setting,
)
from shared.model_snapshot.slug_utils import (
    insert_model_with_slug_retry,
    validate_bi_safe_slug,
)
from shared.semantic.graph_order import fact_anchor_violation
from shared.schemas.measure_kinds import is_composite
from shared.semantic.model_alerts import record_alert
from shared.recipes.schema import (
    CombineSchemaError,
    SemanticProgramSchemaError,
    collect_combine_references,
    validate_semantic_program,
)
# Bug-8350 R2 MED-3 — reuse the canonical placeholder-secret validator so
# the import path's strength check cannot drift from the one dispatch time
# already applies (Bug-5951 / Bug-8349).
from shared.webhooks.agent_event_types import (
    InvalidAgentEventFilters,
    validate_agent_event_filters,
)
from shared.webhooks.dispatcher import is_valid_signing_secret

# Bug-8350-R2-adjacent (found while fixing the webhook-secret-import strength
# check below; filed separately -- see
# docs/execution/issue-intake/2026-07-28-project-rehydrator-undefined-logger.md):
# `logger` was referenced (`logger.warning(...)`) at four call sites in this
# module's secret-stripping paths with no module-level `logger` ever defined,
# so any import bundle that actually triggered `_find_sensitive_config_keys`
# (the exact security guard those call sites implement) would crash with
# NameError instead of stripping the leaked keys and logging a warning.
logger = logging.getLogger(__name__)

PROJECT_EXPORT_FORMAT = "tessallite-project/v1"

# Bug-8350 R2 MED-3 — minimum character length for an imported
# webhook_signing_secret, mirroring shared/config/settings.py's own
# JWT_SECRET_KEY startup check (>= 32 chars). The in-app generator
# (shared.webhooks.dispatcher.generate_signing_secret,
# secrets.token_urlsafe(32)) always produces ~43 characters, so this floor
# rejects anything drastically weaker without rejecting a legitimately
# generated secret.
_MIN_IMPORTED_WEBHOOK_SECRET_LEN = 32


def aggregate_not_imported_warnings(
    model_name: str, not_imported: list[AggregateNotImported] | None
) -> list[ImportWarningResponse]:
    """One import warning per aggregate the import did not create, with why."""
    return [
        make_import_warning(
            code="model_import.aggregate_not_valid",
            params={
                "aggregate": item.physical_table_name,
                "model": model_name,
                "reason": item.reason,
            },
            detail=(
                f"Aggregate {item.physical_table_name} of model {model_name} "
                f"was not imported because it does not fit the imported "
                f"model: {item.reason}"
            ),
        )
        for item in not_imported or []
    ]


def _imported_agent_context_derived_at(payload: dict[str, Any]) -> datetime | None:
    """Restore the prompt-visible derived-state marker without old timestamps.

    New bundles carry ``context_derived`` so a derived context with empty lists
    survives import as available context. Older bundles have no marker; infer
    the historical intent from non-empty derived fields and otherwise keep the
    row in the safe never-derived state. ``aggregates_summary`` is read only
    as such a hint from bundles written before Bug-11070 removed the field.
    """
    marker = payload.get("context_derived")
    if marker is None:
        marker = any(
            payload.get(field)
            for field in (
                "aggregates_summary", "calendar_aliases", "dimension_aliases",
            )
        )
    else:
        # The exporter emits a JSON boolean. Treat malformed values (for
        # example the string ``"false"``) as not-derived rather than allowing
        # truthiness to upgrade a degraded imported context.
        marker = marker is True
    return datetime.now(timezone.utc) if marker else None

# Bundle FORMAT versions this importer understands. v1 = no per-version
# snapshots (every imported version honest-degrades). v2 (Bug-7623) = each
# version may carry its own portable ``snapshot_json`` so a restore reproduces
# that version's real shape. Both import; the per-version handling routes on
# ``_bundle_carries_version_snapshots`` below.
_SUPPORTED_BUNDLE_VERSIONS: frozenset[int] = frozenset({1, 2})
# Bundles at or above this version carry per-version ``snapshot_json`` payloads.
_MIN_VERSION_SNAPSHOT_BUNDLE_VERSION = 2




# judge_mode is a three-value enum enforced by the API (agent_config.py pattern
# ^(async|sync|off)$) and a DB CHECK (judge_mode IN ('sync','async','off')).
# Kept beside the other import-hardening helpers so every reader knows import
# routes untyped judge_mode through here.
_VALID_JUDGE_MODES = ("sync", "async", "off")


def coerce_imported_judge_mode(value: Any) -> tuple[str, bool]:
    """Validate an explicitly supplied mode without changing its value."""
    if value in _VALID_JUDGE_MODES:
        return value, False
    raise ProjectImportError("agent_config.config.judge_mode: expected sync, async or off")




def _bundle_carries_version_snapshots(bundle: dict[str, Any]) -> bool:
    """True when the bundle's FORMAT version is new enough to carry each model
    version's own portable ``snapshot_json`` (Bug-7623). Old (v1) bundles never
    do, so every imported version honest-degrades for them.
    """
    try:
        version = int(bundle.get("schema_version") or 0)
    except (TypeError, ValueError):
        return False
    return version >= _MIN_VERSION_SNAPSHOT_BUNDLE_VERSION


# The optional sections a bundle may carry (architecture_project-import-export.md,
# "Explicit sections"). The export request accepts the same names.
PROJECT_BUNDLE_SECTIONS: frozenset[str] = frozenset({
    "connections", "llm_configs", "agent_config", "cross_model_recipes",
    "conformed_dimensions", "project_settings", "access_bindings",
})

# Agent settings import copies as written. Model, provider and rubric ids are
# remapped; judge mode, event filters and the signing secret have their own checks.
_IMPORTED_AGENT_SETTINGS = (
    "enabled", "display_name", "project_brief", "agent_role", "tone_preset",
    "tone_overrides", "brand_guidelines", "safety_policy", "content_rules",
    "planner_guidance", "default_locale", "disclosure_text",
    "judge_block_visibility", "show_thought_process", "show_semantic_query",
    "show_physical_query", "feedback_enabled", "conversation_retention_days",
    "webhook_url",
)


def _section_problems(bundle: dict[str, Any]) -> list[str]:
    """An unknown section name, or a section holding data that is not listed."""
    listed = bundle.get("included_sections", [])
    if not isinstance(listed, list) or not all(isinstance(name, str) for name in listed):
        return ["included_sections must be a list of section names"]
    problems = [
        f"included_sections names unknown section {name!r}"
        for name in sorted(set(listed) - PROJECT_BUNDLE_SECTIONS)
    ]
    problems.extend(
        f"section {name!r} holds data but is not listed in included_sections"
        for name in sorted(PROJECT_BUNDLE_SECTIONS - set(listed))
        if bundle.get(name) not in (None, [], {})
    )
    return problems


def _check_rows(rows: Any, path: str, *required: str, unique: bool = True) -> None:
    if not isinstance(rows, list):
        raise ProjectImportError(f"{path} must be a list")
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ProjectImportError(f"{path}[{index}] must be an object")
        for field in required:
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ProjectImportError(f"{path}[{index}].{field} must be a nonempty string")
        if required and unique:
            key = required[0]
            if row[key] in seen:
                raise ProjectImportError(f"{path}[{index}].{key} is duplicated")
            seen.add(row[key])


_AGENT_PROVIDERS = (
    "answer_llm_config_id", "judge_llm_config_id",
    "aggregate_llm_config_id", "glossary_llm_config_id",
)


def _agent_setting_problems(agent_section: Any) -> list[str]:
    """Agent settings the settings API would refuse, named by field."""
    from pydantic import ValidationError

    from shared.schemas.domains.agent_config import AgentConfigUpsert
    from shared.webhooks.ssrf import validate_webhook_url

    if agent_section is None:
        return []
    if not isinstance(agent_section, dict):
        return ["agent_config must be an object"]
    config = agent_section.get("config", {})
    if not isinstance(config, dict):
        return ["agent_config.config must be an object"]
    for field in (*_AGENT_PROVIDERS, "primary_model_id", "judge_rubric_id"):
        value = config.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return [f"agent_config.config.{field} must be a nonempty string or null"]
    for name in ("models", "model_contexts"):
        _check_rows(agent_section.get(name, []), f"agent_config.{name}", "model_id")
    for index, context in enumerate(agent_section.get("model_contexts", [])):
        for field in ("example_questions", "calendar_aliases", "dimension_aliases"):
            if not isinstance(context.get(field, []), list):
                return [f"agent_config.model_contexts[{index}].{field} must be a list"]
        for field in ("model_overview", "analytical_capabilities", "abbreviation_conflict_rules"):
            if context.get(field) is not None and not isinstance(context[field], str):
                return [f"agent_config.model_contexts[{index}].{field} must be text or null"]
    rubrics = agent_section.get("judge_rubrics", [])
    _check_rows(rubrics, "agent_config.judge_rubrics", "id", "name")
    for index, rubric in enumerate(rubrics):
        _check_rows(rubric.get("sections", []), f"agent_config.judge_rubrics[{index}].sections")
    values = {field: config[field] for field in _IMPORTED_AGENT_SETTINGS if field in config}
    problems = []
    try:
        AgentConfigUpsert.model_validate(values, strict=True)
    except ValidationError as exc:
        problems.extend(
            f"agent_config.config.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
    url = values.get("webhook_url")
    if isinstance(url, str) and url.strip():
        try:
            validate_webhook_url(url)
        except ValueError as exc:
            problems.append(f"agent_config.config.webhook_url: {exc}")
    if "judge_mode" in config:
        try:
            coerce_imported_judge_mode(config["judge_mode"])
        except ProjectImportError as exc:
            problems.append(str(exc))
    return problems


def _resolve_agent_references(
    ac: dict[str, Any],
    model_id_remap: dict[str, str],
    providers: dict[str, str],
    rubric_id_remap: dict[str, str],
    warnings: list[ImportWarningResponse],
) -> tuple[dict[str, UUID | None], list[UUID], list[tuple[UUID, dict[str, Any]]]]:
    """Use only destination project ids, checking enablement on the rows we will write."""
    from shared.schemas.domains.agent_config import validate_agent_enablement

    def resolve_agent_id(path: str, old_id: str, mapping: dict[str, str]) -> UUID | None:
        if old_id in mapping:
            return UUID(mapping[old_id])
        warnings.append(make_import_warning(
            code="project_import.agent_reference_missing",
            params={"field": path, "reference": old_id},
            detail=f"{path} was not restored because {old_id} is unavailable in the project.",
        ))
        return None

    config_data = ac.get("config", {})
    resolved = {}
    references = {
        "primary_model_id": model_id_remap,
        "judge_rubric_id": rubric_id_remap,
        **dict.fromkeys(_AGENT_PROVIDERS, providers),
    }
    for field, mapping in references.items():
        if config_data.get(field) is not None:
            resolved[field] = resolve_agent_id(
                f"agent_config.config.{field}", config_data[field], mapping,
            )

    allowed_models = []
    for index, row in enumerate(ac.get("models", [])):
        model_id = resolve_agent_id(
            f"agent_config.models[{index}].model_id", row["model_id"], model_id_remap,
        )
        if model_id is not None:
            allowed_models.append(model_id)
    try:
        validate_agent_enablement(
            config_data.get("enabled", False), resolved.get("answer_llm_config_id"),
            len(allowed_models),
        )
    except ValueError as exc:
        raise ProjectImportError(
            f"agent_config: {exc}. Include the answer provider and allowed models or disable the agent."
        ) from exc

    contexts = []
    for index, row in enumerate(ac.get("model_contexts", [])):
        context_id = resolve_agent_id(
            f"agent_config.model_contexts[{index}].model_id", row["model_id"], model_id_remap,
        )
        if context_id is not None:
            contexts.append((context_id, row))
    return resolved, allowed_models, contexts


# Provenance values an access binding may carry (shared/db/models.py,
# UserAccessBinding.source).
_ACCESS_BINDING_SOURCES = ("manual", "sso_group")


def _access_binding_problems(bindings: Any) -> list[str]:
    """Access bindings whose user, role, scope or provenance is not valid.

    An absent or null ``model_slug`` is a project-level grant; any other value
    must name a model by its exported slug, so a malformed scope can never
    become a project-wide grant.
    """
    from pydantic import ValidationError

    from shared.schemas.domains.governance_advanced import UserAccessBindingCreate

    if bindings is None:
        return []
    if not isinstance(bindings, list):
        return ["access_bindings must be a list"]
    problems = []
    for index, binding in enumerate(bindings):
        if not isinstance(binding, dict):
            problems.append(f"access_bindings[{index}] must be an object")
            continue
        scope = binding.get("model_slug")
        if scope is not None and (not isinstance(scope, str) or not scope.strip()):
            problems.append(
                f"access_bindings[{index}].model_slug must be a model slug, "
                "or null for a project-level binding"
            )
        if binding.get("source", "manual") not in _ACCESS_BINDING_SOURCES:
            problems.append(
                f"access_bindings[{index}].source must be one of {list(_ACCESS_BINDING_SOURCES)}"
            )
        try:
            UserAccessBindingCreate.model_validate(
                {"user_identity": binding.get("user_identity"), "role": binding.get("role")},
                strict=True,
            )
        except ValidationError as exc:
            problems.extend(
                f"access_bindings[{index}].{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
    return problems


def _portable_secret_problem(value: Any, path: str) -> str | None:
    """A passphrase-encrypted secret must be nonempty base64 text."""
    try:
        if not isinstance(value, str) or not base64.b64decode(value, validate=True):
            raise ValueError("empty secret")
    except (ValueError, binascii.Error):
        return f"{path} must be nonempty base64 encrypted data"
    return None


def _open_portable_secret(passphrase_fernet: Fernet, value: str) -> bytes:
    """Decrypt a secret that ``_portable_secret_problems`` admitted."""
    return passphrase_fernet.decrypt(base64.b64decode(value, validate=True))


def _portable_secret_problems(bundle: dict[str, Any], listed: list[str]) -> list[str]:
    """Connection credentials, provider API keys and the agent signing secret
    the import would decrypt, when their representation is not valid."""
    if not bundle.get("credentials_included"):
        return []
    supplied = []
    for section, field in (("connections", "credentials"), ("llm_configs", "api_key")):
        if section in listed:
            supplied.extend(
                (row[field], f"{section}[{index}].{field}")
                for index, row in enumerate(bundle[section])
                if field in row
            )
    agent = bundle.get("agent_config") if "agent_config" in listed else None
    config = agent.get("config") if isinstance(agent, dict) else None
    if isinstance(config, dict) and config.get("webhook_signing_secret") is not None:
        supplied.append(
            (config["webhook_signing_secret"], "agent_config.config.webhook_signing_secret")
        )
    return [
        problem for value, path in supplied
        if (problem := _portable_secret_problem(value, path))
    ]


def _validate_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate the bundle and return the admitted project setting values."""
    if bundle.get("export_format") != PROJECT_EXPORT_FORMAT:
        raise ProjectImportError(
            f"Unsupported export_format: {bundle.get('export_format')!r}"
        )
    version = bundle.get("schema_version")
    if type(version) is not int or version not in _SUPPORTED_BUNDLE_VERSIONS:
        raise ProjectImportError(
            f"Unsupported schema_version: {bundle.get('schema_version')}"
        )
    if not isinstance(bundle.get("models"), list):
        # Always present in a bundle; an explicit empty list is an empty project.
        raise ProjectImportError("models must be a list of model snapshots")
    problems = _section_problems(bundle)
    if problems:
        raise ProjectImportError("; ".join(problems))
    listed = bundle.get("included_sections", [])
    for section_key in listed:
        val = bundle.get(section_key)
        if val is None:
            # Bug-6290 backwards compat: bundles exported before the fix
            # carry agent_config=None when no ProjectAgentConfig row
            # existed.  Treat that as "section absent" rather than
            # rejecting the bundle, so already-produced bundles re-import.
            if section_key == "agent_config":
                continue
            raise ProjectImportError(
                f"included_sections lists '{section_key}' but the field is "
                f"null/missing"
            )

    for section in ("cross_model_recipes", "conformed_dimensions"):
        if section in listed:
            _check_rows(bundle[section], section)
    if "connections" in listed:
        _check_rows(bundle["connections"], "connections", "id", "display_name", "connection_type")
    if "llm_configs" in listed:
        _check_rows(
            bundle["llm_configs"], "llm_configs",
            "id", "provider", "display_name", "model_name", unique=False,
        )
    # Preflight all supplied config bags before project creation/replacement.
    settings = {}
    seen_keys = set()
    rows = bundle.get("project_settings") if "project_settings" in listed else None
    if rows is not None and not isinstance(rows, list):
        problems.append("project_settings must be a list")
        rows = []
    for index, ps in enumerate(rows or []):
        if not isinstance(ps, dict) or not isinstance(ps.get("key"), str) or "value" not in ps:
            problems.append(f"project_settings[{index}] must have a setting key and value")
            continue
        key, value = ps["key"], ps["value"]
        if key in seen_keys:
            problems.append(f"project_settings[{index}] repeats setting {key!r}")
            continue
        seen_keys.add(key)
        if key != "git_remote":
            try:
                validate_project_setting(key, value)
                settings[key] = value
            except KeyError:
                problems.append(f"Unknown project setting {key!r}")
            except (ValueError, TypeError, OverflowError):
                problems.append(f"Invalid value for project setting {key!r}")
            continue
        try:
            settings[key] = portable_git_remote_value(value, reject_extra_fields=True)
        except ValueError as exc:
            problems.append(str(exc))
        if "credentials" in ps and not bundle.get("credentials_included"):
            problems.append("Git credentials require credentials_included=true and a passphrase envelope")
        if "credentials" in ps:
            problem = _portable_secret_problem(ps["credentials"], "git_remote.credentials")
            if problem:
                problems.append(problem)
    provider_ids = set()
    for section in ("connections", "llm_configs"):
        for index, row in enumerate(bundle.get(section) or []):
            try:
                sanitise_imported_config(row.get("config", {}), label=f"{section}[{index}]")
            except ProjectImportError as exc:
                problems.append(str(exc))
                continue
            if section == "llm_configs":
                from shared.llm.sa_auth import service_account_auth_allowed, uses_service_account_auth
                from shared.llm.adapter import validate_provider_options
                key = row.get("id")
                if not isinstance(key, str) or not key or key in provider_ids:
                    problems.append(f"llm_configs[{index}].id: expected a unique provider configuration id")
                else:
                    provider_ids.add(key)
                options = row.get("config") or {}
                if "use_operator" in options:
                    try:
                        validate_provider_options(
                            row.get("provider", ""), row.get("base_url"), options, has_key="api_key" in row,
                        )
                    except ValueError as exc:
                        problems.append(f"llm_configs[{index}].config: {exc}")
                if uses_service_account_auth(row.get("provider", ""), row.get("config") or {}) and not service_account_auth_allowed():
                    problems.append(f"llm_configs[{index}].config: service-account authentication is disabled on this installation")
    if "agent_config" in listed:
        problems.extend(_agent_setting_problems(bundle.get("agent_config")))
    if "access_bindings" in listed:
        problems.extend(_access_binding_problems(bundle["access_bindings"]))
    problems.extend(_portable_secret_problems(bundle, listed))
    if problems:
        raise ProjectImportError("; ".join(problems))
    # Bug-6631: validate model id presence and uniqueness. A bundle whose
    # model snapshots lack an ``id`` (malformed export or hand-edited JSON)
    # would crash deep in the rehydrator with a cryptic KeyError. Duplicate
    # model ids (corrupt merge, copy-paste) would silently overwrite the
    # first model with the second during import.
    # The model id lives at ms["model"]["id"] (the nested model dict), not
    # at the snapshot top level.
    models = bundle["models"]
    seen_model_ids: set[str] = set()
    for idx, ms in enumerate(models):
        try:
            validate_snapshot_structure(ms)
        except SnapshotSchemaError as exc:
            raise ProjectImportError(f"models[{idx}]: {exc}") from exc
        model_dict = ms.get("model") or {}
        mid = model_dict.get("id")
        if not mid:
            raise ProjectImportError(
                f"Model snapshot at index {idx} is missing a required "
                f"'model.id' field"
            )
        mid_str = str(mid)
        if mid_str in seen_model_ids:
            raise ProjectImportError(
                f"Duplicate model id {mid_str!r} in bundle (index {idx})"
            )
        seen_model_ids.add(mid_str)
        try:
            reject_retired_snapshot_fields(ms)
        except SnapshotSchemaError as exc:
            raise ProjectImportError(
                f"models[{idx}]: {exc}"
            ) from exc

        try:
            validate_pocket_import_fields(ms)
        except SnapshotSchemaError as exc:
            raise ProjectImportError(
                f"Model snapshot at index {idx} (id {mid_str!r}): {exc}"
            ) from exc

        # P3-C6: enforce canonical fact ownership before staging any project
        # row. Import bypasses the model authoring endpoints, so a canonical
        # fact cannot enter the destination without exactly one group owner.
        anchor_error = fact_anchor_violation(
            ms.get("tables") or [],
            fact_groups=ms.get("fact_groups") or [],
        )
        if anchor_error:
            fact_names = [
                str(t.get("physical_name") or t.get("alias") or "?")
                for t in (ms.get("tables") or [])
            ]
            raise ProjectImportError(
                f"Model snapshot at index {idx} (id {mid_str!r}) violates "
                f"the fact-population contract: {anchor_error}"
            )
        try:
            validate_snapshot_values(ms)
        except SnapshotSchemaError as exc:
            raise ProjectImportError(f"models[{idx}]: {exc}") from exc
    return settings


def _referenced_export_connection_ids(
    bundle: dict[str, Any], *, resolvable_ids: set[str] | None = None,
) -> set[str]:
    """Bug-7296: export-side connection ids referenced by any model's sources
    /targets.

    The ``project_connection_id`` on each data_source / data_target names an
    export-side connection id. A ``connection_mapping`` key is "consumed" only
    if it appears here — a key naming a connection no model references is a
    no-op the import should surface as a warning rather than silently ignore.

    Bug-11711: a historical version snapshot the import keeps restorable is
    rebound through the same mapping (``insert_model_versions``), so its
    sources/targets count too; otherwise a mapping needed only by an older
    version would be reported unused and, if dropped, that version would be
    imported as not restorable.
    """
    return {
        key
        for _, _, refs in _connection_snapshots(bundle, resolvable_ids)
        for key in refs
    }


def _connection_snapshots(bundle: dict[str, Any], resolvable_ids: set[str] | None):
    """Only restorable history participates in connection selection and validation."""
    carries_history = _bundle_carries_version_snapshots(bundle)
    for model in bundle.get("models") or []:
        snapshots = _iter_pinned_model_snapshots(model) if carries_history else [model]
        for index, snapshot in enumerate(snapshots):
            refs = {
                str(row["project_connection_id"])
                for section in ("data_sources", "data_targets")
                for row in snapshot.get(section) or []
                if isinstance(row, dict) and row.get("project_connection_id")
            }
            # A version with even one missing connection becomes a placeholder.
            if index == 0 or resolvable_ids is None or refs <= resolvable_ids:
                yield (model.get("model") or {}).get("slug"), snapshot, refs


def _check_source_bindings(
    bundle: dict[str, Any], included: set[str], mapping: dict[str, str],
    destination_types: dict[str, str],
) -> set[str]:
    """Return the source constraints used by both preview and execution."""
    exported = bundle.get("connections") or [] if "connections" in included else []
    original_types = {
        str(row["id"]): row["connection_type"] for row in exported
        if row.get("connection_type")
    }
    resolvable = {str(row["id"]) for row in exported} | set(mapping)
    sources = set()
    for slug, snapshot, _ in _connection_snapshots(bundle, resolvable):
        try:
            refuse_connector_type_rebind(
                snapshot, destination_types, connection_mapping=mapping,
                original_connection_types=original_types,
            )
        except ModelImportError as exc:
            raise ProjectImportError(f"Model '{slug}': {exc}") from exc
        sources.update(
            str(row["project_connection_id"]) for row in snapshot.get("data_sources") or []
            if isinstance(row, dict) and row.get("project_connection_id")
        )
    return sources


def _applied_connection_mapping(
    bundle: dict[str, Any], mapping: dict[str, str], included: set[str],
) -> dict[str, str]:
    """Mappings installed for rebinding or connection retention, in both import modes."""
    exported_ids = {
        str(connection["id"]) for connection in bundle.get("connections") or []
    } if "connections" in included else set()
    if not mapping:
        return {}
    used_ids = exported_ids | _referenced_export_connection_ids(
        bundle, resolvable_ids=exported_ids | set(mapping),
    )
    return {key: target for key, target in mapping.items() if key in used_ids}


def _unused_connection_mapping_warning_detail(
    unused_mapping_keys: list[str],
) -> str:
    """Bug-7296: diagnostic text for mapping keys the import never consumed."""
    return (
        "connection_mapping entries were not used by any imported "
        "model and did not match any target connection (no data "
        "source/target referenced these export connection ids, and "
        "no connection was retained by them): "
        + ", ".join(sorted(unused_mapping_keys))
    )


def _post_import_actions_for_bundle(
    bundle: dict[str, Any],
    *,
    models_requiring_deploy: list[str] | None = None,
) -> list[str]:
    """Derive the post-import follow-up actions for a bundle.

    Shared by the real importer (which knows exactly which models need a
    redeploy) and the dry-run planner (which conservatively flags a redeploy
    whenever any model carries a deployed-version snapshot).
    """
    actions: list[str] = []
    if models_requiring_deploy is None:
        needs_deploy = any(
            ms.get("exported_deployed_version_id") for ms in bundle.get("models", [])
        )
    else:
        needs_deploy = bool(models_requiring_deploy)
    if needs_deploy:
        actions.append("redeploy_required")
    if any(ms.get("aggregates") for ms in bundle.get("models", [])):
        actions.append("refresh_aggregates")
    if any(ms.get("pockets") for ms in bundle.get("models", [])):
        actions.append("refresh_pockets")
    return actions


async def _count_rows(
    tenant_db: AsyncSession, model_cls: Any, project_id: UUID
) -> int:
    result = await tenant_db.execute(
        select(func.count())
        .select_from(model_cls)
        .where(model_cls.project_id == project_id)
    )
    return int(result.scalar_one() or 0)


async def _count_rows_by_model(
    tenant_db: AsyncSession, model_cls: Any, model_id: UUID
) -> int:
    result = await tenant_db.execute(
        select(func.count())
        .select_from(model_cls)
        .where(model_cls.model_id == model_id)
    )
    return int(result.scalar_one() or 0)


async def _model_cascade_counts(
    tenant_db: AsyncSession, project_id: UUID
) -> dict[str, Any]:
    """Per-model cascade row volume that ``delete_model_cascade`` would remove.

    Bug-4263: ``delete_counts["models"]`` reports only how many model rows a
    replace deletes — it understates blast radius because each replaced model
    cascades away its aggregates, pockets and query/route logs. This counts the
    high-volume child tables per model so the dry-run plan shows the true
    deletion scope.

    Runs on the (non-hot) dry-run preview path only. ``route_logs`` has no
    ``model_id`` column; it is reached through ``query_logs`` exactly as the
    cascade SQL does, so its count mirrors what the delete removes.
    """
    rows = (await tenant_db.execute(
        select(Model.id, Model.slug, Model.display_name)
        .where(Model.project_id == project_id)
    )).all()

    per_model: list[dict[str, Any]] = []
    totals = {
        "aggregates": 0,
        "pockets": 0,
        "query_logs": 0,
        "query_miss_logs": 0,
        "route_logs": 0,
    }
    for model_id, slug, display_name in rows:
        aggregates = await _count_rows_by_model(
            tenant_db, AggregateDefinition, model_id
        )
        pockets = await _count_rows_by_model(
            tenant_db, PocketDefinition, model_id
        )
        query_logs = await _count_rows_by_model(tenant_db, QueryLog, model_id)
        query_miss_logs = await _count_rows_by_model(
            tenant_db, QueryMissLog, model_id
        )
        # route_logs reach a model via query_logs.id (no direct model_id),
        # matching the cascade-delete subquery.
        route_logs = int((await tenant_db.execute(
            select(func.count())
            .select_from(RouteLog)
            .where(
                RouteLog.query_log_id.in_(
                    select(QueryLog.id).where(QueryLog.model_id == model_id)
                )
            )
        )).scalar_one() or 0)

        counts = {
            "aggregates": aggregates,
            "pockets": pockets,
            "query_logs": query_logs,
            "query_miss_logs": query_miss_logs,
            "route_logs": route_logs,
        }
        for key, value in counts.items():
            totals[key] += value
        per_model.append({
            "model_id": str(model_id),
            "slug": slug,
            "display_name": display_name,
            "counts": counts,
        })

    return {"per_model": per_model, "totals": totals}


def _incoming_counts(bundle: dict[str, Any], included: set[str]) -> dict[str, int]:
    """Rows the bundle would create, gated by included_sections."""
    agent_config = bundle.get("agent_config") or {}
    return {
        "models": len(bundle.get("models", []) or []),
        "connections": (
            len(bundle.get("connections", []) or [])
            if "connections" in included
            else 0
        ),
        "llm_configs": (
            len(bundle.get("llm_configs", []) or [])
            if "llm_configs" in included
            else 0
        ),
        "project_settings": (
            len(bundle.get("project_settings", []) or [])
            if "project_settings" in included
            else 0
        ),
        "access_bindings": (
            len(bundle.get("access_bindings", []) or [])
            if "access_bindings" in included
            else 0
        ),
        "judge_rubrics": (
            len(agent_config.get("judge_rubrics", []) or [])
            if "agent_config" in included
            else 0
        ),
        "agent_model_links": (
            len(agent_config.get("models", []) or [])
            if "agent_config" in included
            else 0
        ),
        "agent_model_contexts": (
            len(agent_config.get("model_contexts", []) or [])
            if "agent_config" in included
            else 0
        ),
        "cross_model_recipes": (
            len(bundle.get("cross_model_recipes", []) or [])
            if "cross_model_recipes" in included
            else 0
        ),
        "conformed_dimensions": (
            len(bundle.get("conformed_dimensions", []) or [])
            if "conformed_dimensions" in included
            else 0
        ),
    }


async def _replace_delete_counts(
    tenant_db: AsyncSession,
    project_id: UUID,
    included: set[str],
) -> dict[str, int]:
    """Count rows the replace mode would delete, honouring the section-scoped
    delete safety (F-020-05). Models are always replaced; every other entity
    is only deleted when its owning section is present in the bundle. The
    counts therefore mirror exactly what ``import_project`` would remove.
    """
    counts: dict[str, int] = {}
    # Models (and their cascade) are always deleted on replace.
    counts["models"] = await _count_rows(tenant_db, Model, project_id)

    if "agent_config" in included:
        counts["agent_conversations"] = await _count_rows(
            tenant_db, AgentConversation, project_id
        )
        counts["agent_webhook_dlq"] = await _count_rows(
            tenant_db, AgentWebhookDlq, project_id
        )
        counts["agent_model_contexts"] = await _count_rows(
            tenant_db, ProjectAgentModelContext, project_id
        )
        counts["agent_model_links"] = await _count_rows(
            tenant_db, ProjectAgentModel, project_id
        )
        counts["agent_configs"] = await _count_rows(
            tenant_db, ProjectAgentConfig, project_id
        )
        counts["judge_rubrics"] = await _count_rows(
            tenant_db, AgentJudgeRubric, project_id
        )

    if "cross_model_recipes" in included:
        counts["cross_model_recipes"] = await _count_rows(
            tenant_db, ProjectCrossModelRecipe, project_id
        )

    if "conformed_dimensions" in included:
        counts["conformed_dimensions"] = await _count_rows(
            tenant_db, ConformedDimension, project_id
        )

    if "llm_configs" in included:
        counts["llm_configs"] = await _count_rows(
            tenant_db, LLMProviderConfig, project_id
        )

    if "project_settings" in included:
        counts["project_settings"] = await _count_rows(
            tenant_db, ProjectSetting, project_id
        )

    if "access_bindings" in included:
        counts["access_bindings"] = await _count_rows(
            tenant_db, UserAccessBinding, project_id
        )

    return counts


def _normalise_connection_mapping(
    connection_mapping: dict[str, str] | None,
) -> dict[str, str]:
    """Validate and canonicalise caller-supplied connection_mapping targets to str(UUID)."""
    if not connection_mapping:
        return {}
    normalised: dict[str, str] = {}
    for export_id, raw_target in connection_mapping.items():
        if not isinstance(raw_target, (str, UUID)) or not str(raw_target).strip():
            raise ProjectImportError(
                f"Invalid connection_mapping target {raw_target!r} is not a valid "
                f"connection id"
            )
        try:
            normalised[str(export_id)] = str(UUID(str(raw_target)))
        except (ValueError, AttributeError, TypeError) as exc:
            raise ProjectImportError(
                f"Invalid connection_mapping target {raw_target!r} is not a valid "
                f"connection id"
            ) from exc
    return normalised


def _validate_connection_mapping_ownership(
    mapping_target_ids: set[str],
    pre_existing_conn_ids: set[str],
) -> None:
    """Reject connection_mapping targets that do not belong to the target project."""
    unknown = mapping_target_ids - pre_existing_conn_ids
    if unknown:
        raise ProjectImportError(
            "connection_mapping points at connection ids that do not "
            "belong to this project: " + ", ".join(sorted(unknown))
        )


async def _connection_plan(
    bundle: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    project_id: UUID | None,
    mode: str,
    included: set[str],
    connection_mapping: dict[str, str] | None,
    has_creds: bool,
) -> tuple[list[dict[str, Any]], list[ImportWarningResponse], int]:
    """Model how each exported connection resolves against the target, plus
    the count of pre-existing connections that would be pruned as orphans in
    replace mode. Mirrors step 4 / step 4b of ``import_project``.
    """
    normalised_mapping = _normalise_connection_mapping(connection_mapping)
    if "connections" not in included and not normalised_mapping:
        # Bug-7308: No connections section means "leave connections untouched"
        # — consistent with every other absent optional section.  No
        # connections are pruned regardless of mode.
        return [], [], 0

    existing_by_key: dict[tuple[str, str], ProjectConnection] = {}
    by_id: dict[str, ProjectConnection] = {}
    if project_id is not None:
        rows = await tenant_db.execute(
            select(ProjectConnection).where(
                ProjectConnection.project_id == project_id
            )
        )
        conns = list(rows.scalars().all())
        existing_by_key = {
            (c.display_name, c.connection_type): c for c in conns
        }
        by_id = {str(c.id): c for c in conns}

    if normalised_mapping:
        _validate_connection_mapping_ownership(
            set(normalised_mapping.values()),
            set(by_id),
        )

    # The connection plan reads a bundle that is not converted yet, so this
    # checks every saved version: on a worker thread, as in ``_admit_bundle``.
    applied_mapping = await asyncio.to_thread(
        _applied_connection_mapping, bundle, normalised_mapping, included,
    )
    source_ids = await asyncio.to_thread(
        _check_source_bindings, bundle, included, applied_mapping,
        {key: by_id[key].connection_type for key in applied_mapping.values()},
    )
    unused = [key for key in normalised_mapping if key not in applied_mapping]
    warnings = []
    if unused:
        warnings.append(make_import_warning(
            code="project_import.connection_mapping_unused",
            params={"count": len(unused)},
            detail=_unused_connection_mapping_warning_detail(unused),
        ))
    if "connections" not in included:
        # Bug-11512: mirror import_project's Bug-6296 branch — a mapping
        # supplied for a bundle without a connections section is validated
        # above and applied as-is; still nothing is pruned (Bug-7308).
        # Bug-11622: as in import_project, only a key some model's
        # source/target references is consumed; the rest are reported unused.
        return [
            {
                "export_connection_id": export_id,
                "is_source": export_id in source_ids,
                "display_name": None,
                "connection_type": None,
                "action": "use_mapping",
                "target_connection_id": target_id,
            }
            for export_id, target_id in applied_mapping.items()
        ], warnings, 0

    export_conns = bundle.get("connections", []) or []
    actions: list[dict[str, Any]] = []
    retained_ids: set[str] = set()
    for ec in export_conns:
        export_id = str(ec["id"])
        mapped_id = applied_mapping.get(export_id)
        if has_creds:
            action = "create_from_credentials"
        elif mode == "create":
            action = "create_deferred_credentials"
        else:
            action = "requires_mapping"
        target_id: str | None = None

        if mapped_id:
            action = "use_mapping"
            target_id = mapped_id
            retained_ids.add(target_id)
        elif project_id is not None:
            matched = existing_by_key.get(
                (ec.get("display_name"), ec.get("connection_type"))
            )
            if matched:
                action = "auto_match"
                target_id = str(matched.id)
                retained_ids.add(target_id)

        if action == "create_deferred_credentials":
            connection_name = str(ec.get("display_name") or export_id)
            warnings.append(make_import_warning(
                code="project_import.connection_deferred",
                params={"connection": connection_name},
                detail=(
                    f"dry-run: connection '{connection_name}' will be created "
                    "with deferred credentials; configure real credentials "
                    f"before querying (export id {export_id})"
                ),
            ))
        elif action == "requires_mapping":
            connection_name = str(ec.get("display_name") or export_id)
            warnings.append(make_import_warning(
                code="project_import.connection_mapping_required",
                params={"connection": connection_name},
                detail=(
                    f"dry-run: connection '{connection_name}' has no target "
                    "match and the bundle carries no credentials; a "
                    f"connection_mapping entry is required for export id {export_id}"
                ),
            ))

        actions.append({
            "export_connection_id": export_id,
            "is_source": export_id in source_ids,
            "display_name": ec.get("display_name"),
            "connection_type": ec.get("connection_type"),
            "action": action,
            "target_connection_id": target_id,
        })

    exported_ids = {str(connection["id"]) for connection in export_conns}
    for export_id, target_id in applied_mapping.items():
        if export_id not in exported_ids:
            actions.append({
                "export_connection_id": export_id,
                "is_source": export_id in source_ids,
                "display_name": None,
                "connection_type": None,
                "action": "use_mapping",
                "target_connection_id": target_id,
            })
            retained_ids.add(target_id)

    orphan_count = 0
    if mode == "replace" and project_id is not None:
        orphan_count = len(set(by_id) - retained_ids)
    return actions, warnings, orphan_count


async def _operator_selection_plan(
    bundle: dict[str, Any], db: AsyncSession, project_id: UUID | None, *, lock: bool = False,
) -> dict[str, ImportWarningResponse]:
    """Only a live, matching destination grant can survive replacement."""
    if "llm_configs" not in bundle.get("included_sections", []):
        return {}
    selected = [
        row for row in bundle.get("llm_configs") or []
        if (row.get("config") or {}).get("use_operator") is True
    ]
    if not selected:
        return {}

    authorized = set()
    origin = bundle.get("exported_from")
    if project_id is not None and isinstance(origin, dict) and origin.get("project_id") == str(project_id):
        provider = LLMProviderConfig
        stmt = select(provider.id, provider.provider, provider.model_name).where(
            provider.project_id == project_id,
            provider.config.contains({"use_operator": True}),
            provider.encrypted_api_key.is_(None),
            provider.base_url.is_(None) | (provider.base_url == ""),
        )
        if lock:
            stmt = stmt.with_for_update()
        authorized = {
            (str(key), name, model) for key, name, model in (await db.execute(stmt)).all()
        }

    by_config: dict[str, ImportWarningResponse] = {}
    for row in selected:
        if (row["id"], row["provider"], row["model_name"]) in authorized:
            continue
        name = row["display_name"]
        by_config[row["id"]] = make_import_warning(
            code="project_import.operator_key_unavailable",
            params={"provider_name": name},
            detail=(
                f"Provider '{name}' has no matching operator key authorization in this project. "
                "Import clears the selection. A project administrator must set a project key "
                "or explicitly select the operator key before using this provider."
            ),
        )
    return by_config


async def _git_credential_reset_warning(bundle, tenant_db, project_id):
    if "project_settings" not in bundle.get("included_sections", []):
        return None
    if any(ps.get("key") == "git_remote" and "credentials" in ps
           for ps in bundle.get("project_settings", [])):
        return None
    existing = (await tenant_db.execute(
        select(ProjectSetting.value_json).where(
            ProjectSetting.project_id == project_id, ProjectSetting.key == "git_remote",
        )
    )).scalar_one_or_none()
    if isinstance(existing, dict) and existing.get("encrypted_token"):
        return make_import_warning(
            code="project_import.git_credentials_reset", params={},
            detail="Replacement removes the destination project's Git access token. "
                   "Authenticated Git saves and deployments require a new token after import.",
        )
    return None


async def _jit_default_role_warning(
    db: AsyncSession, role: str | None, *, excluding_project_id: UUID | None,
) -> ImportWarningResponse | None:
    if role is None:
        return None
    existing_roles = await load_jit_default_roles(db, excluding_project_id=excluding_project_id)
    conflicts = sorted(existing_roles - {role})
    if conflicts:
        return make_import_warning(
            code="project_import.jit_default_role_conflict",
            params={"imported_role": role, "destination_roles": conflicts},
            detail=(
                f"The imported default sign-in role ({role}) conflicts with defaults in "
                f"other projects in this tenant ({', '.join(conflicts)}). Import preserves "
                "the setting. Sign-ins that need the default can fail until the defaults agree."
            ),
        )
    return None


def _refuse_new_project_slug(slug: str) -> None:
    try:
        refuse_catalog_separator(slug, label="Project slug")
    except ValueError as exc:
        raise ProjectImportError(str(exc)) from exc


async def _project_model_slugs(tenant_db: AsyncSession, project_id: UUID) -> set[str]:
    return {row[0] for row in (await tenant_db.execute(
        select(Model.slug).where(Model.project_id == project_id)
    )).all()}


async def _import_target_project(
    tenant_db: AsyncSession, mode: str, target_slug: str,
) -> Project | None:
    """The destination project of a planned import, refused as the import refuses it."""
    project: Project | None = (
        await tenant_db.execute(
            select(Project).where(Project.slug == target_slug)
        )
    ).scalar_one_or_none()
    if mode == "create":
        if project is not None:
            raise ProjectImportError(
                f"Project slug '{target_slug}' already exists "
                f"(use mode='replace' to overwrite)"
            )
        _refuse_new_project_slug(target_slug)
    elif mode == "replace":
        if project is None:
            raise ProjectImportError(
                f"Project slug '{target_slug}' not found for replace"
            )
    else:
        raise ProjectImportError(f"Unknown import mode: {mode!r}")
    return project


async def plan_project_import_connections(
    bundle: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    mode: str = "create",
    project_slug_override: str | None = None,
) -> list[dict[str, Any]]:
    """How each exported connection resolves before any mapping is chosen.

    The import dialog needs each connection's role and resolution to offer
    mappings, and the complete preview cannot run until the mappings it
    requires are supplied. This reads only the bundle and the destination's
    connections, decrypts nothing and needs no passphrase, so it never stands
    in for the complete preview that confirmation requires.
    """
    await asyncio.to_thread(_validate_bundle, bundle)
    target_slug = project_slug_override or bundle["project"]["slug"]
    project = await _import_target_project(tenant_db, mode, target_slug)
    actions, _, _ = await _connection_plan(
        bundle,
        tenant_db,
        project_id=project.id if project is not None else None,
        mode=mode,
        included=set(bundle.get("included_sections", [])),
        connection_mapping=None,
        has_creds=bool(bundle.get("credentials_included", False)),
    )
    return actions


async def plan_project_import(
    bundle: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    mode: str = "create",
    project_slug_override: str | None = None,
    project_display_name_override: str | None = None,
    model_slug_overrides: dict[str, str] | None = None,
    persona_slug_overrides: dict[str, str] | None = None,
    connection_mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return the non-mutating import plan for dry-run callers (F-020-E3).

    Computes what a real ``import_project`` would delete and create without
    touching the tenant DB. Replace-mode deletion counts honour the
    section-scoped delete safety (F-020-05) and the deferred connection
    orphan-prune (F-020-01), so the plan reflects exactly what would happen.
    The caller is responsible for rolling back the (read-only) transaction.
    """
    project_settings, bundle = await _admit_bundle(bundle)
    _validate_slug_overrides(model_slug_overrides, persona_slug_overrides)

    included = set(bundle.get("included_sections", []))
    model_ids = {}
    for index, snapshot in enumerate(bundle.get("models") or []):
        model_id = str(snapshot["model"]["id"])
        model_ids[model_id] = model_id
        try:
            await validate_snapshot_variant_eligibility(snapshot, action="imported")
        except SnapshotSchemaError as exc:
            raise ProjectImportError(f"models[{index}]: {exc}") from exc
    _prepare_project_declarations_for_import(bundle, included, model_ids)
    project_data = bundle["project"]
    target_slug = project_slug_override or project_data["slug"]
    target_display = project_display_name_override or project_data["display_name"]
    has_creds = bundle.get("credentials_included", False)

    project = await _import_target_project(tenant_db, mode, target_slug)

    project_id: UUID | None = None
    delete_counts: dict[str, int] = {}
    # Bug-4263: cascade row volume the replace would delete per model.
    model_cascade_counts: dict[str, Any] = {"per_model": [], "totals": {}}

    if mode == "replace":
        project_id = project.id
        delete_counts = await _replace_delete_counts(
            tenant_db, project_id, included
        )
        model_cascade_counts = await _model_cascade_counts(
            tenant_db, project_id
        )

    connection_actions, warnings, orphan_connection_count = await _connection_plan(
        bundle,
        tenant_db,
        project_id=project_id,
        mode=mode,
        included=included,
        connection_mapping=connection_mapping,
        has_creds=has_creds,
    )
    operator_warnings = await _operator_selection_plan(bundle, tenant_db, project_id)
    extend_known_import_warnings(warnings, operator_warnings.values())
    if mode == "replace":
        delete_counts["orphan_connections"] = orphan_connection_count
        reset_warning = await _git_credential_reset_warning(bundle, tenant_db, project_id)
        if reset_warning:
            extend_known_import_warnings(warnings, (reset_warning,))
    if "project_settings" in included:
        jit_warning = await _jit_default_role_warning(
            tenant_db, project_import_jit_default_role(project_settings), excluding_project_id=project_id,
        )
        if jit_warning:
            extend_known_import_warnings(warnings, (jit_warning,))

    model_slugs: list[str] = []
    replaced_slugs = {entry["slug"] for entry in model_cascade_counts["per_model"]}
    for model_snap in bundle.get("models", []) or []:
        old_slug = model_snap.get("model", {}).get("slug", "")
        resolved = (model_slug_overrides or {}).get(old_slug, old_slug)
        # Bug-6291: validate resolved model slugs in the dry-run planner
        # so that the preview rejects BI-unsafe slugs rather than passing
        # a plan that the actual import would 422.
        try:
            validate_bi_safe_slug(resolved, label="Model slug")
            if resolved not in replaced_slugs:
                refuse_catalog_separator(resolved, label="Model slug")
        except ValueError as exc:
            raise ProjectImportError(str(exc)) from exc
        model_slugs.append(resolved)

    # Bug-5267: detect slug collisions in the dry-run planner too.
    _plan_seen: dict[str, int] = {}
    for _pi, _ps in enumerate(model_slugs):
        if _ps in _plan_seen:
            raise ProjectImportError(
                f"Model slug collision: models at positions "
                f"{_plan_seen[_ps]} and {_pi} both resolve to "
                f"slug '{_ps}'. Adjust model_slug_overrides to "
                f"avoid duplicates."
            )
        _plan_seen[_ps] = _pi

    # Bug-6291: persona slug override values are already validated by
    # _validate_slug_overrides at the top; here we validate persona
    # slugs already in the bundle content (not just overrides) so the
    # (not just overrides) so the dry-run cannot pass for a bundle
    # whose actual import would be rejected by _insert_personas.
    _overrides = persona_slug_overrides or {}
    for model_snap in bundle.get("models", []) or []:
        for p in model_snap.get("personas", []) or []:
            raw_slug = p.get("slug") or ""
            final_slug = _overrides.get(raw_slug, raw_slug)
            try:
                validate_bi_safe_slug(final_slug, label="Persona slug")
            except ValueError as exc:
                raise ProjectImportError(str(exc)) from exc
            # Bug-10649: same Technical-persona lock as _insert_personas.
            from shared.security.persona_resolver import (
                reserved_technical_identity_error,
            )
            _reserved = reserved_technical_identity_error(
                slug=final_slug, name=p.get("name"), allow_builtin_row=True,
                includes_hidden_columns=p.get("includes_hidden_columns"),
                is_builtin_technical=p.get("is_builtin_technical"),
            )
            if _reserved:
                raise ProjectImportError(
                    f"Persona {p.get('name') or final_slug!r}: {_reserved}"
                )
    if persona_slug_overrides:
        for old, new in persona_slug_overrides.items():
            try:
                validate_bi_safe_slug(
                    new,
                    label=f"Persona slug override '{old}' -> '{new}'",
                )
            except ValueError as exc:
                raise ProjectImportError(str(exc)) from exc

    return {
        "mode": mode,
        "target_project_id": str(project_id) if project_id else None,
        "target_project_slug": target_slug,
        "target_project_display_name": target_display,
        "target_project_exists": project is not None,
        "will_create_project": mode == "create",
        "will_replace_project": mode == "replace",
        "delete_counts": delete_counts,
        "model_cascade_counts": model_cascade_counts,
        "incoming_counts": _incoming_counts(bundle, included),
        "connection_actions": connection_actions,
        "model_slugs": model_slugs,
        "post_import_actions": _post_import_actions_for_bundle(bundle),
        "warnings": normalize_import_warnings(
            warnings, source="project_import"
        ),
    }


def _validate_slug_overrides(
    model_slug_overrides: dict[str, str] | None,
    persona_slug_overrides: dict[str, str] | None,
) -> None:
    """Bug-6291: preflight validation of ALL override values.

    Runs at the start of both the dry-run planner and the actual import
    so that every override value is validated even if it targets a
    model/persona not present in the bundle (unused overrides).
    """
    if model_slug_overrides:
        for old, new in model_slug_overrides.items():
            try:
                validate_bi_safe_slug(
                    new, label=f"Model slug override '{old}' -> '{new}'"
                )
            except ValueError as exc:
                raise ProjectImportError(str(exc)) from exc
    if persona_slug_overrides:
        for old, new in persona_slug_overrides.items():
            try:
                validate_bi_safe_slug(
                    new,
                    label=f"Persona slug override '{old}' -> '{new}'",
                )
            except ValueError as exc:
                raise ProjectImportError(str(exc)) from exc


def _validate_semantic_program_sections(
    bundle: dict[str, Any],
    included: set[str],
) -> None:
    """Reject bundles that would silently drop pinned shared calculations.

    Current declarations need editable project rows. Historical declarations
    are self-contained in their authentic version snapshots and must not
    recreate an object that was deleted from the current model.
    """
    current_semantic_ids: set[str] = set()
    for model_index, model_snapshot in enumerate(bundle.get("models") or []):
        pinned_snapshots = _iter_pinned_model_snapshots(model_snapshot)
        for declaration_index, declaration in enumerate(
            pinned_snapshots[0].get("semantic_programs") or []
        ):
            if not isinstance(declaration, dict):
                raise ProjectImportError(
                    f"models[{model_index}].semantic_programs[{declaration_index}] "
                    "must be an object"
                )
            declaration_id = declaration.get("id")
            if not isinstance(declaration_id, str) or not declaration_id:
                raise ProjectImportError(
                    f"models[{model_index}].semantic_programs[{declaration_index}] "
                    "requires a stable id"
                )
            current_semantic_ids.add(declaration_id)
        for version_index, pinned_snapshot in enumerate(pinned_snapshots[1:], 1):
            for declaration_index, declaration in enumerate(
                pinned_snapshot.get("semantic_programs") or []
            ):
                if not isinstance(declaration, dict):
                    raise ProjectImportError(
                        "models[%d].model_versions[%d].snapshot_json."
                        "semantic_programs[%d] must be an object"
                        % (model_index, version_index - 1, declaration_index)
                    )
                declaration_id = declaration.get("id")
                if not isinstance(declaration_id, str) or not declaration_id:
                    raise ProjectImportError(
                        "models[%d].model_versions[%d].snapshot_json."
                        "semantic_programs[%d] requires a stable id"
                        % (model_index, version_index - 1, declaration_index)
                    )
                if declaration.get("semantic_program") is None:
                    raise ProjectImportError(
                        "models[%d].model_versions[%d].snapshot_json."
                        "semantic_programs[%d] requires its historical definition"
                        % (model_index, version_index - 1, declaration_index)
                    )
                try:
                    validate_semantic_program(declaration["semantic_program"])
                except SemanticProgramSchemaError as exc:
                    raise ProjectImportError(
                        "models[%d].model_versions[%d].snapshot_json."
                        "semantic_programs[%d] is malformed: %s"
                        % (model_index, version_index - 1, declaration_index, exc)
                    ) from exc
    if not current_semantic_ids:
        return
    if "cross_model_recipes" not in included:
        raise ProjectImportError(
            "Model snapshots contain shared-calculation declarations but "
            "the project bundle does not include the cross_model_recipes section"
        )
    recipe_semantic_ids = {
        str(recipe.get("id"))
        for recipe in bundle.get("cross_model_recipes") or []
        if isinstance(recipe, dict)
        and recipe.get("semantic_program") is not None
        and recipe.get("id")
    }
    missing_semantic_ids = current_semantic_ids - recipe_semantic_ids
    if missing_semantic_ids:
        raise ProjectImportError(
            "Model snapshots contain shared-calculation declarations that "
            "are missing from cross_model_recipes: "
            + ", ".join(sorted(missing_semantic_ids))
        )


class _AdmittedSnapshot(dict):
    """A saved version's snapshot that passed ``version_snapshot_problem``.

    The check reads the whole snapshot and a project carries hundreds of them,
    so an import makes it once, while it converts the bundle.
    """


def _iter_pinned_model_snapshots(model_snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Return current plus authentic historical model shapes in a bundle.

    Project export v2 carries each ``ModelVersion.snapshot_json`` below the
    current model snapshot.  Section dependency checks must inspect both copies:
    dropping a project section that only an older deployed version references
    would still create an unusable same-release backup.
    """
    pinned = [model_snapshot]
    for version in model_snapshot.get("model_versions") or []:
        if not isinstance(version, dict):
            continue
        snapshot = version.get("snapshot_json")
        if (
            not version.get("snapshot_unavailable")
            and isinstance(snapshot, dict)
            and (
                isinstance(snapshot, _AdmittedSnapshot)
                or version_snapshot_problem(snapshot) is None
            )
        ):
            pinned.append(snapshot)
    return pinned


def _convert_legacy_composite_pins(bundle: dict[str, Any]) -> dict[str, Any]:
    """Convert operand copies in old exports to home-only composite pins.

    Only a measure's stable FK proves the home. An unprovable or ambiguous
    link is refused; independent declarations are left intact.
    """
    # Only semantic declarations are changed. Keep the large table/column and
    # version payloads shared read-only instead of deep-copying the history.
    converted = dict(bundle)
    converted["models"] = []
    for model_snapshot in bundle.get("models") or []:
        admitted = {id(pinned) for pinned in _iter_pinned_model_snapshots(model_snapshot)[1:]}
        copied = dict(model_snapshot)
        copied["model_versions"] = [
            {**version, "snapshot_json": (
                _AdmittedSnapshot if id(version["snapshot_json"]) in admitted else dict
            )(version["snapshot_json"])}
            if isinstance(version, dict) and isinstance(version.get("snapshot_json"), dict)
            else version
            for version in model_snapshot.get("model_versions") or []
        ]
        converted["models"].append(copied)
    homes: dict[str, tuple[str, str]] = {}
    for model_snapshot in converted.get("models") or []:
        model_id = str((model_snapshot.get("model") or {}).get("id") or "")
        for pinned in _iter_pinned_model_snapshots(model_snapshot):
            for measure in pinned.get("measures") or []:
                if not isinstance(measure, dict) or not is_composite(measure):
                    continue
                recipe_id = measure.get("semantic_program_id")
                if not recipe_id:
                    continue
                link = (model_id, str(measure.get("id") or ""))
                if not link[1] or (str(recipe_id) in homes and homes[str(recipe_id)] != link):
                    raise ProjectImportError("composite definition has an ambiguous home measure link")
                homes[str(recipe_id)] = link
    for model_snapshot in converted.get("models") or []:
        model_id = str((model_snapshot.get("model") or {}).get("id") or "")
        for pinned in _iter_pinned_model_snapshots(model_snapshot):
            declarations = pinned.get("semantic_programs") or []
            if not isinstance(declarations, list):
                continue  # The existing section validator reports malformed shapes.
            pinned["semantic_programs"] = [
                declaration for declaration in declarations
                if not (
                    isinstance(declaration, dict)
                    and str(declaration.get("id")) in homes
                    and homes[str(declaration.get("id"))][0] != model_id
                )
            ]
            linked_here = {
                str(measure.get("semantic_program_id"))
                for measure in pinned.get("measures") or []
                if isinstance(measure, dict)
                and is_composite(measure)
                and measure.get("semantic_program_id")
            }
            present = {
                str(declaration.get("id"))
                for declaration in pinned["semantic_programs"]
                if isinstance(declaration, dict)
            }
            if linked_here - present:
                raise ProjectImportError("composite home measure has no pinned definition")
            for declaration in pinned["semantic_programs"]:
                if not isinstance(declaration, dict):
                    continue
                home = homes.get(str(declaration.get("id")))
                if home is None:
                    if declaration.get("home_measure_id") is not None:
                        raise ProjectImportError("composite definition has no proven home measure")
                    continue
                if home[0] != model_id:
                    raise ProjectImportError("composite definition is pinned outside its home model")
                marker = declaration.get("home_measure_id")
                if marker is not None and str(marker) != home[1]:
                    raise ProjectImportError("composite definition home link disagrees with the measure")
            pinned["semantic_programs"] = [
                {**declaration, "home_measure_id": homes[str(declaration.get("id"))][1]}
                if isinstance(declaration, dict) and str(declaration.get("id")) in homes
                else declaration
                for declaration in pinned["semantic_programs"]
            ]
    return converted


async def _admit_bundle(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The admitted project settings and the converted bundle.

    Reading a project's history takes seconds. It runs on a worker thread, so
    the service keeps answering its other requests; nothing here uses the
    database session.
    """
    def admit() -> tuple[dict[str, Any], dict[str, Any]]:
        return _validate_bundle(bundle), _convert_legacy_composite_pins(bundle)

    return await asyncio.to_thread(admit)


def _collect_project_pks(
    bundle: dict[str, Any], model_id_remap: dict[str, str], pk_map: dict[str, str],
) -> None:
    """Allocate one destination id for every row of every model and saved version."""
    for model_snapshot in bundle.get("models") or []:
        old_model_id = str((model_snapshot.get("model") or {}).get("id") or "")
        if old_model_id in model_id_remap:
            pk_map[old_model_id] = model_id_remap[old_model_id]
        for snapshot in _iter_pinned_model_snapshots(model_snapshot):
            _collect_pks(snapshot, pk_map)


def _required_project_sections_for_pinned_declarations(
    bundle: dict[str, Any],
) -> set[str]:
    """Return project sections required by the current editable shape."""
    required: set[str] = set()
    for model_snapshot in bundle.get("models") or []:
        if not isinstance(model_snapshot, dict):
            continue
        if model_snapshot.get("semantic_programs"):
            required.add("cross_model_recipes")
    return required



def _prepare_project_declarations_for_import(
    bundle: dict[str, Any], included: set[str], model_ids: dict[str, str],
    pk_map: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[int]]]:
    """Validate editable and current pinned declarations without changing the bundle."""
    _validate_semantic_program_sections(bundle, included)
    if "cross_model_recipes" not in included:
        return [], [], {}

    recipes = bundle.get("cross_model_recipes") or []
    pinned = []
    positions: dict[str, list[int]] = {}
    for snapshot in bundle.get("models") or []:
        model_id = str(snapshot["model"]["id"])
        for declaration in snapshot.get("semantic_programs") or []:
            if declaration.get("semantic_program") is None:
                raise ProjectImportError(
                    f"Model '{model_id}' pinned semantic declaration "
                    f"{declaration.get('id')!r} requires semantic_program"
                )
            positions.setdefault(model_id, []).append(len(pinned))
            # The resolver consumes the recipe envelope. Its legacy fields
            # are removed from the immutable declaration after remapping.
            pinned.append({"steps": [], "combine": None, **declaration})

    rewritten = _prepare_cross_model_recipes_for_import(
        {**bundle, "cross_model_recipes": [*recipes, *pinned]}, model_ids, pk_map,
    )
    return rewritten[:len(recipes)], rewritten[len(recipes):], positions


def _prepare_cross_model_recipes_for_import(
    bundle: dict[str, Any],
    model_id_remap: dict[str, str],
    shared_pk_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Pure preflight: remap and validate every durable recipe reference.

    Legacy rows continue to resolve step names/measures. Typed semantic
    declarations resolve explicit model/FactGroup/measure/conformed-binding
    UUIDs and are rewritten with the same cross-model PK map used by the model
    snapshots, so a project import cannot leave a declaration pointing back to
    the source project.
    """
    from shared.semantic.model_validator import snapshot_measure_structure, snapshot_operand_problem

    definitions: dict[str, set[str]] = {}
    structures = {}
    for model_snapshot in bundle.get("models", []) or []:
        model_data = model_snapshot.get("model") or {}
        old_model_id = str(model_data.get("id") or "")
        definitions[old_model_id] = {
            measure["name"]
            for measure in (model_snapshot.get("measures") or [])
            if isinstance(measure, dict)
            and isinstance(measure.get("name"), str)
            and measure["name"]
        }
        structures[old_model_id] = snapshot_measure_structure(model_snapshot)

    rewritten_recipes = deepcopy(bundle.get("cross_model_recipes", []) or [])
    for recipe_index, recipe in enumerate(rewritten_recipes):
        if not isinstance(recipe, dict):
            raise ProjectImportError(
                f"cross_model_recipe:index-{recipe_index}$ must be an object"
            )
        identity = str(
            recipe.get("id") or recipe.get("name") or f"index-{recipe_index}"
        )
        prefix = f"cross_model_recipe:{identity}"
        if shared_pk_map is not None:
            recipe_id = recipe.get("id")
            if isinstance(recipe_id, str) and recipe_id in shared_pk_map:
                recipe["id"] = shared_pk_map[recipe_id]
        semantic_program = recipe.get("semantic_program")
        if semantic_program is not None:
            steps = recipe.get("steps")
            if steps != []:
                raise ProjectImportError(
                    f"{prefix}$.steps must be empty for a semantic_program declaration"
                )
            if recipe.get("combine") is not None:
                raise ProjectImportError(
                    f"{prefix}$.combine must be null for a semantic_program declaration"
                )
            try:
                validate_semantic_program(semantic_program)
            except SemanticProgramSchemaError as exc:
                raise ProjectImportError(f"{prefix}{exc.path}: {exc.detail}") from exc
            for operand_index, operand in enumerate(semantic_program["operands"]):
                operand_path = f"$.semantic_program.operands[{operand_index}]"
                old_model_id = str(operand["model_id"])
                if old_model_id not in model_id_remap:
                    raise ProjectImportError(
                        f"{prefix}{operand_path}.model_id is unmapped: {old_model_id!r}"
                    )
                if reason := snapshot_operand_problem(structures[old_model_id], operand):
                    raise ProjectImportError(f"{prefix}{operand_path}.{reason}")
            if shared_pk_map is not None:
                recipe_id = recipe.get("id")
                if isinstance(recipe_id, str) and recipe_id in shared_pk_map:
                    recipe["id"] = shared_pk_map[recipe_id]
                recipe["semantic_program"] = _rewrite_node(
                    semantic_program, shared_pk_map, path=("semantic_programs", "semantic_program")
                )
            continue
        steps = recipe.get("steps")
        if not isinstance(steps, list):
            raise ProjectImportError(f"{prefix}$.steps must be a list")

        steps_by_name: dict[str, list[dict[str, Any]]] = {}
        step_name_indices: dict[str, int] = {}
        for step_index, step in enumerate(steps):
            step_path = f"$.steps[{step_index}]"
            if not isinstance(step, dict):
                raise ProjectImportError(f"{prefix}{step_path} must be an object")
            step_name = step.get("name")
            if not isinstance(step_name, str) or not step_name:
                raise ProjectImportError(
                    f"{prefix}{step_path}.name must be a non-empty string"
                )
            normalized_name = step_name.lower()
            if normalized_name in step_name_indices:
                raise ProjectImportError(
                    f"{prefix}{step_path}.name duplicates step name {step_name!r} "
                    f"at index {step_name_indices[normalized_name]}"
                )
            step_name_indices[normalized_name] = step_index
            old_model_id = step.get("model_id")
            if not isinstance(old_model_id, str) or not old_model_id:
                raise ProjectImportError(
                    f"{prefix}{step_path}.model_id must be a non-empty string"
                )
            new_model_id = model_id_remap.get(old_model_id)
            if new_model_id is None:
                raise ProjectImportError(
                    f"{prefix}{step_path}.model_id is unmapped: {old_model_id!r}"
                )
            measures = step.get("measures")
            if not isinstance(measures, list):
                raise ProjectImportError(
                    f"{prefix}{step_path}.measures must be a list"
                )
            for measure_index, measure_name in enumerate(measures):
                measure_path = f"{step_path}.measures[{measure_index}]"
                if not isinstance(measure_name, str) or not measure_name:
                    raise ProjectImportError(
                        f"{prefix}{measure_path} must be a non-empty string"
                    )
                if measure_name not in definitions.get(old_model_id, set()):
                    raise ProjectImportError(
                        f"{prefix}{measure_path} references missing measure "
                        f"{measure_name!r}"
                    )
            step["model_id"] = new_model_id
            steps_by_name.setdefault(step_name, []).append(step)

        combine = recipe.get("combine")
        if combine is None:
            continue
        try:
            references = collect_combine_references(combine)
        except CombineSchemaError as exc:
            raise ProjectImportError(f"{prefix}{exc.path}: {exc.detail}") from exc
        for reference in references:
            candidates = steps_by_name.get(reference.step, [])
            if len(candidates) != 1:
                raise ProjectImportError(
                    f"{prefix}{reference.path}.step must identify exactly one "
                    f"recipe step; got {reference.step!r}"
                )
            if reference.measure not in candidates[0]["measures"]:
                raise ProjectImportError(
                    f"{prefix}{reference.path}.measure references undeclared "
                    f"measure {reference.measure!r}"
                )
    return rewritten_recipes


def _check_import_service_account_key(connector, credential_bytes, display_name) -> None:
    """Refuse an imported BigQuery key file whose sign-in addresses are not Google's.

    The check the connection save route applies, applied to a connection that
    arrives by import. Source database addresses are imported as given.
    """
    import json as _json

    from shared.security.service_account_key import (
        assert_service_account_endpoints_allowed,
        parse_service_account_info,
    )

    if (normalize_connection_type((connector or "").lower()) or "") != "bigquery":
        return
    creds = {}
    if credential_bytes:
        try:
            parsed = _json.loads(credential_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                creds = parsed
        except (ValueError, UnicodeDecodeError):
            creds = {}
    try:
        sa_info = parse_service_account_info(creds)
        assert_service_account_endpoints_allowed(sa_info)
    except ValueError as exc:
        raise ProjectImportError(
            f"Connection '{display_name}' was rejected: {exc}"
        ) from exc


# Default ``actor`` for import_project when no human importer is threaded in
# (internal/seed contexts). The F-021-04 importer-admin-binding guarantee below
# is skipped for this sentinel — there is no human owner to grant admin to.
_IMPORT_ACTOR_DEFAULT = "project-import"


async def _override_imported_connection(
    db: AsyncSession, project_id: UUID, connection_id: UUID,
    exported: dict[str, Any], encrypted_credentials: bytes, *, label: str,
) -> None:
    # Fable R2 FINDING-1: a bundle's secrets never reach the live config.
    override_config = sanitise_imported_config(
        exported.get("config", {}), label=label, name=exported.get("display_name"),
    )
    connection = await db.get(
        ProjectConnection, connection_id,
        with_for_update={"key_share": True}, populate_existing=True,
    )
    if connection is None or connection.project_id != project_id:
        raise ProjectImportError(f"Connection override target {connection_id} is no longer in the project.")
    # A storage target can be mapped to another connector, but its settings and
    # credentials only work on the connector they were exported from.
    if normalize_connection_type(exported["connection_type"]) != normalize_connection_type(connection.connection_type):
        raise ProjectImportError(
            f"Connection '{connection.display_name}' ({connection.connection_type}) cannot take the "
            f"credentials and configuration of '{exported.get('display_name')}' "
            f"({exported['connection_type']}). Import without overriding connections, or map "
            f"'{exported.get('display_name')}' to a connection of the same type."
        )
    try:
        previous = freeze_target_execution_connection(connection)
        proposed = replace(previous, config=override_config, encrypted_credentials=encrypted_credentials)
        await invalidate_artifacts_for_connection(
            db, connection_id, reason="import_override_connections",
            storage_edit=connection_routing_fingerprint(previous) != connection_routing_fingerprint(proposed),
        )
    except (PhysicalCleanupIdentityError, ValueError) as exc:
        raise ProjectImportError(f"Cannot override connection {connection_id}: {exc}") from exc
    connection.config = override_config
    connection.encrypted_credentials = encrypted_credentials


async def import_project(
    bundle: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    mode: str = "create",
    project_slug_override: str | None = None,
    project_display_name_override: str | None = None,
    model_slug_overrides: dict[str, str] | None = None,
    persona_slug_overrides: dict[str, str] | None = None,
    connection_mapping: dict[str, str] | None = None,
    override_connections: bool = False,
    acknowledge_git_credential_reset: bool = False,
    system_fernet: Fernet | None = None,
    passphrase_fernet: Fernet | None = None,
    actor: str = _IMPORT_ACTOR_DEFAULT,
    actor_account_id: UUID | None = None,
) -> dict[str, Any]:
    """Import a ProjectBundle into the tenant.

    Returns an ImportProjectResponse-shaped dict. The caller is
    responsible for committing the session.
    """
    project_settings, bundle = await _admit_bundle(bundle)
    _validate_slug_overrides(model_slug_overrides, persona_slug_overrides)

    # Bug-7623: does this bundle's FORMAT version carry per-version snapshots?
    carries_version_snapshots = _bundle_carries_version_snapshots(bundle)

    has_creds = bundle.get("credentials_included", False)
    if has_creds and (not passphrase_fernet or not system_fernet):
        raise ProjectImportError(
            "Credentials in bundle but no passphrase/fernet provided"
        )

    warnings: list[ImportWarningResponse] = []
    # Authenticate every present token before any replacement writes. Presence,
    # rather than truthiness, decides whether a credential is being supplied.
    git_tokens = {}
    for ps in bundle.get("project_settings") or []:
        if ps.get("key") == "git_remote" and "credentials" in ps:
            plaintext = _open_portable_secret(passphrase_fernet, ps["credentials"])
            try:
                if not plaintext.decode("utf-8").strip():
                    raise ValueError("empty token")
            except (UnicodeError, ValueError) as exc:
                raise ProjectImportError("git_remote.credentials must contain a nonempty UTF-8 token") from exc
            git_tokens[ps["key"]] = system_fernet.encrypt(plaintext).decode("ascii")
    included = set(bundle.get("included_sections", []))
    project_data = bundle["project"]
    target_slug = project_slug_override or project_data["slug"]
    target_display = (
        project_display_name_override or project_data["display_name"]
    )

    # Required destination FKs cannot be silently cleared to make an import fit.
    available_llm_ids = {
        str(row["id"]) for row in bundle.get("llm_configs", [])
    } if "llm_configs" in included else set()
    destination_id = None
    if mode == "replace" and "llm_configs" not in included:
        destination_id = (await tenant_db.execute(
            select(Project.id).where(Project.slug == target_slug)
        )).scalar_one_or_none()
        if destination_id is not None:
            available_llm_ids = {str(value) for value in (await tenant_db.execute(
                select(LLMProviderConfig.id).where(LLMProviderConfig.project_id == destination_id)
            )).scalars()}
    reference_problems = []
    for index, snapshot in enumerate(bundle.get("models", [])):
        for family in ("model", "ai_scheduler_config"):
            for field in ("llm_config_id", "glossary_llm_config_id"):
                reference = (snapshot.get(family) or {}).get(field)
                if reference is not None and str(reference) not in available_llm_ids:
                    reference_problems.append(f"models[{index}].{family}.{field}: unresolved destination reference {reference}")
    if reference_problems:
        raise ProjectImportError("; ".join(reference_problems))

    # Bug-8096: allocate every replacement model id and validate/remap recipe
    # JSON before create/replace performs its first database mutation. A bad
    # recipe bundle therefore cannot create a project or delete an existing one.
    model_id_remap = {
        str(model_snapshot["model"]["id"]): str(uuid.uuid4())
        for model_snapshot in (bundle.get("models") or [])
    }
    # A ConformedDimension is project-scoped, while its explicit bindings are
    # repeated in the participating model snapshots.  Allocate one shared
    # destination id per exported identity before rewriting any model so two
    # snapshots cannot accidentally fork one common semantic identity.
    conformed_id_remap: dict[str, str] = {}
    conformed_metadata: dict[str, tuple[Any, ...]] = {}
    # Bug-13238: old identity id -> old owning model id (project.model.object).
    conformed_owner: dict[str, str] = {}
    conformed_rows = bundle.get("conformed_dimensions") or []
    for identity_index, identity in enumerate(conformed_rows):
        if not isinstance(identity, dict):
            raise ProjectImportError(
                f"conformed_dimensions[{identity_index}] must be an object"
            )
        old_identity_id = str(identity.get("id") or "")
        try:
            UUID(old_identity_id)
        except (ValueError, AttributeError):
            raise ProjectImportError(
                f"conformed_dimensions[{identity_index}] requires a UUID id"
            )
        if old_identity_id in conformed_id_remap:
            raise ProjectImportError(
                f"Duplicate ConformedDimension id {old_identity_id!r} in bundle"
            )
        conformed_id_remap[old_identity_id] = str(uuid.uuid4())
        conformed_metadata[old_identity_id] = (
            identity.get("name"),
            identity.get("display_name"),
        )
        if identity.get("owner_model_id"):
            conformed_owner[old_identity_id] = str(identity["owner_model_id"])

    # Bundles created before the explicit project section can still carry v9
    # model snapshots. Derive one map from those pinned declarations rather
    # than creating one identity per model; conflicting metadata is malformed
    # and must fail before any project mutation.
    for model_snapshot in bundle.get("models") or []:
        for identity in model_snapshot.get("conformed_dimensions") or []:
            if not isinstance(identity, dict):
                raise ProjectImportError(
                    "model conformed_dimensions entries must be objects"
                )
            old_identity_id = str(identity.get("id") or "")
            try:
                UUID(old_identity_id)
            except (ValueError, AttributeError):
                raise ProjectImportError(
                    "model conformed_dimensions entries require UUID ids"
                )
            metadata = (
                identity.get("name"),
                identity.get("display_name"),
            )
            if old_identity_id in conformed_metadata:
                if conformed_metadata[old_identity_id] != metadata:
                    raise ProjectImportError(
                        f"ConformedDimension {old_identity_id} has conflicting metadata"
                    )
            else:
                conformed_metadata[old_identity_id] = metadata
                conformed_id_remap[old_identity_id] = str(uuid.uuid4())
            if identity.get("owner_model_id"):
                conformed_owner.setdefault(old_identity_id, str(identity["owner_model_id"]))
            if not isinstance(identity.get("bindings") or [], list):
                raise ProjectImportError(
                    f"ConformedDimension {old_identity_id} bindings must be a list"
                )

    for model_snapshot in bundle.get("models") or []:
        for identity in model_snapshot.get("conformed_dimensions") or []:
            old_identity_id = str(identity.get("id") or "")
            if old_identity_id not in conformed_id_remap:
                raise ProjectImportError(
                    f"Model snapshot references unmapped ConformedDimension {old_identity_id}"
                )
    # Precompute one project-wide UUID map.  Typed shared-calculation
    # declarations span models, so each model snapshot must rewrite a remote
    # measure/FactGroup/binding with the same destination identity as the
    # participating model's own snapshot.  Existing single-model imports keep
    # the same fresh-id semantics; the map is simply shared earlier.
    project_pk_map: dict[str, str] = dict(conformed_id_remap)
    await asyncio.to_thread(_collect_project_pks, bundle, model_id_remap, project_pk_map)
    for recipe in bundle.get("cross_model_recipes") or []:
        if not isinstance(recipe, dict):
            continue
        recipe_id = recipe.get("id")
        if isinstance(recipe_id, str) and recipe_id:
            project_pk_map.setdefault(recipe_id, str(uuid.uuid4()))

    (rewritten_cross_model_recipes, rewritten_pinned_semantic_recipes,
     current_pinned_positions) = _prepare_project_declarations_for_import(
        bundle, included, model_id_remap, project_pk_map,
    )

    # ---------------------------------------------------------------
    # Step 3: Mode dispatch
    # ---------------------------------------------------------------
    replaced_slugs: set[str] = set()
    imported_jit_role = None
    if "project_settings" in included:
        imported_jit_role = project_import_jit_default_role(project_settings)
        if imported_jit_role is not None or mode == "replace":
            # Order imports that write or remove a default before reading the
            # destination. Acquire before replacement can hold model locks.
            await lock_jit_default_import(tenant_db)
    importer = actor if actor and actor != _IMPORT_ACTOR_DEFAULT and not is_service_identity(actor) else None
    recipients = [ab["user_identity"] for ab in bundle.get("access_bindings", [])] if "access_bindings" in included else []
    if mode == "create":
        existing = (
            await tenant_db.execute(
                select(Project).where(Project.slug == target_slug)
            )
        ).scalar_one_or_none()
        if existing:
            raise ProjectImportError(
                f"Project slug '{target_slug}' already exists "
                f"(use mode='replace' to overwrite)"
            )
        _refuse_new_project_slug(target_slug)
        project = Project(
            slug=target_slug,
            display_name=target_display,
            is_active=project_data.get("is_active", True),
        )
        tenant_db.add(project)
        await tenant_db.flush()
        project_id = project.id
        if recipients or importer:
            await authority_fence.fence_binding_targets(
                tenant_db, project_id, recipients, actor=importer, account_id=actor_account_id,
            )
        operator_warnings = await _operator_selection_plan(bundle, tenant_db, None)

    elif mode == "replace":
        project = (
            await tenant_db.execute(select(Project).where(Project.slug == target_slug))
        ).scalar_one_or_none()
        if project is None:
            raise ProjectImportError(
                f"Project slug '{target_slug}' not found for replace"
            )
        await authority_fence.fence_binding_targets(
            tenant_db, project.id, recipients, actor=importer, account_id=actor_account_id,
        )
        from shared.db.model_lock import _acquire_project_definition_lock
        await _acquire_project_definition_lock(tenant_db, project.id)
        project = (
            await tenant_db.execute(select(Project).where(Project.id == project.id))
        ).scalar_one_or_none()
        if project is None:
            raise ProjectImportError(
                f"Project slug '{target_slug}' not found for replace"
            )
        project_id = project.id

        operator_warnings = await _operator_selection_plan(bundle, tenant_db, project_id, lock=True)

        # The project row serializes the complete replacement, including an
        # empty model set and the importer-admin check/insert. Project delete
        # takes the same row before its sorted model locks.
        reset_warning = await _git_credential_reset_warning(bundle, tenant_db, project_id)
        if reset_warning:
            if not acknowledge_git_credential_reset:
                raise ProjectImportError(
                    reset_warning.detail + " Set acknowledge_git_credential_reset=true to proceed."
                )
            extend_known_import_warnings(warnings, (reset_warning,))

        # ---------------------------------------------------------------
        # Step 3: Section-scoped deletion (F-020-05).
        # ---------------------------------------------------------------
        # Only delete what the bundle actually carries. The previous code
        # unconditionally wiped access bindings, agent conversations, agent
        # config, LLM configs, cross-model recipes, and settings on every
        # replace, regardless of included_sections — so the standard export
        # (which omits access_bindings) silently erased every project ACL,
        # leaving the project bootstrap-open, and destroyed conversation
        # history even when the bundle had no agent section. Each delete is
        # now guarded by the presence of its owning section.

        # Models are always exported and replaced (no toggleable section), so
        # the model set is always deleted. F-020-06: use the canonical
        # programmatic cascade (delete_model_cascade) instead of a raw
        # delete(Model) — raw deletion trips the
        # ai_optimizer_runs.telemetry_snapshot_id NO ACTION FK and stale
        # log-table constraints (Bug-411 class). The per-model cascade also
        # removes each model's DataSource/DataTarget rows that RESTRICT-FK to
        # connections, so connections become referenceless for step 4.
        # Sorted by the UUID's string form, byte-identically to
        # ``0194._lock_models`` and ``delete_project_cascade``:
        # ``delete_model_cascade`` acquires each model's advisory lock, so this
        # loop holds N of them until the import transaction ends and must agree
        # on acquisition order with every other multi-model locker.
        replaced_slugs = await _project_model_slugs(tenant_db, project_id)
        model_ids_q = await tenant_db.execute(
            select(Model.id).where(Model.project_id == project_id)
        )
        for mid in sorted((r[0] for r in model_ids_q.all()), key=str):
            errors = await delete_model_cascade(
                tenant_db,
                mid,
                fail_fast=True,
                cleanup_reason="project_replace",
            )
            if errors:
                raise ProjectImportError(
                    f"Replace failed deleting existing model {mid}: "
                    f"{'; '.join(errors)}"
                )

        if "conformed_dimensions" in included or conformed_id_remap:
            # Model cascades have removed all model bindings; identities can
            # now be replaced without violating their RESTRICT FK.
            # The project import already holds every existing model's
            # definition lock while the cascades run.  This project-scoped
            # replacement has no remaining model row to identify, so declare
            # the same deliberate wholesale-import exemption explicitly for
            # the project identity write itself.
            async with model_write_lock_exempt(
                tenant_db,
                "project import: replace conformed identities after model cascades",
            ):
                await tenant_db.execute(
                    delete(ConformedDimension).where(
                        ConformedDimension.project_id == project_id
                    )
                )

        if "agent_config" in included:
            # Agent conversations + history are part of the agent section.
            await tenant_db.execute(
                delete(AgentConversation).where(
                    AgentConversation.project_id == project_id
                )
            )
            await tenant_db.execute(
                delete(AgentWebhookDlq).where(
                    AgentWebhookDlq.project_id == project_id
                )
            )
            await tenant_db.execute(
                delete(ProjectAgentModelContext).where(
                    ProjectAgentModelContext.project_id == project_id
                )
            )
            await tenant_db.execute(
                delete(ProjectAgentModel).where(
                    ProjectAgentModel.project_id == project_id
                )
            )
            await tenant_db.execute(
                delete(ProjectAgentConfig).where(
                    ProjectAgentConfig.project_id == project_id
                )
            )
            await tenant_db.execute(
                delete(AgentJudgeRubric).where(
                    AgentJudgeRubric.project_id == project_id
                )
            )

        if "cross_model_recipes" in included:
            async with model_write_lock_exempt(
                tenant_db,
                "project import: replace shared calculations after model cascades",
            ):
                await tenant_db.execute(
                    delete(ProjectCrossModelRecipe).where(
                        ProjectCrossModelRecipe.project_id == project_id
                    )
                )

        if "llm_configs" in included:
            await tenant_db.execute(
                delete(LLMProviderConfig).where(
                    LLMProviderConfig.project_id == project_id
                )
            )

        # F-020-01: ProjectConnection deletion is DEFERRED to step 4b so the
        # "existing connections" lookup in step 4 can match/remap against live
        # rows before any orphans are pruned.

        if "project_settings" in included:
            await tenant_db.execute(
                delete(ProjectSetting).where(
                    ProjectSetting.project_id == project_id
                )
            )

        if "access_bindings" in included:
            await tenant_db.execute(
                delete(UserAccessBinding).where(
                    UserAccessBinding.project_id == project_id
                )
            )

        project.display_name = target_display
        project.is_active = project_data.get("is_active", True)
        await tenant_db.flush()
    else:
        raise ProjectImportError(f"Unknown import mode: {mode!r}")

    # ---------------------------------------------------------------
    # Step 4: Connections
    # ---------------------------------------------------------------
    conn_id_remap: dict[str, str] = {}
    # F-020-01: pre-existing target connection ids that mapping/auto-match
    # retains. In replace mode any pre-existing connection NOT in this set is
    # an orphan and is pruned at step 4b (after the connection delete was
    # deferred out of step 3).
    pre_existing_conn_ids: set[str] = set()
    retained_conn_ids: set[str] = set()
    # F-020-11 / Bug-11471: validate and canonicalise caller-supplied
    # connection_mapping target ids up front so conn_id_remap and
    # retained_conn_ids always hold canonical str(UUID) values matching
    # pre_existing_conn_ids. Ownership is checked below against the live
    # pre-existing connections of the target project.
    normalised_mapping = _normalise_connection_mapping(connection_mapping)
    applied_mapping = _applied_connection_mapping(bundle, normalised_mapping, included)
    mapping_target_ids = set(normalised_mapping.values())

    if "connections" in included:
        export_conns = bundle.get("connections", [])

        existing_conns_q = await tenant_db.execute(
            select(ProjectConnection).where(
                ProjectConnection.project_id == project_id
            )
        )
        existing_conns_all = existing_conns_q.scalars().all()
        existing_conns = {
            (c.display_name, c.connection_type): c
            for c in existing_conns_all
        }
        pre_existing_conn_ids = {str(c.id) for c in existing_conns_all}

        # F-020-11: every mapping target must belong to the target project
        # (matches the model-import endpoint's clean-400 behaviour). Checked
        # against the live pre-existing connections fetched above so a mapping
        # at a connection from another project (or a non-existent id) fails
        # loud instead of raising a raw FK IntegrityError on model insert.
        _validate_connection_mapping_ownership(
            mapping_target_ids, pre_existing_conn_ids
        )
        # Install referenced mappings before orphan pruning, including history
        # connections absent from the current export connection rows (Bug-12090).
        conn_id_remap.update(applied_mapping)
        retained_conn_ids.update(applied_mapping.values())

        for ec in export_conns:
            export_id = str(ec["id"])

            if export_id in normalised_mapping:
                target_id = normalised_mapping[export_id]
                conn_id_remap[export_id] = target_id
                retained_conn_ids.add(target_id)
                if (
                    override_connections
                    and has_creds
                    and "credentials" in ec
                ):
                    target_conn_id = UUID(target_id)
                    plaintext = _open_portable_secret(passphrase_fernet, ec["credentials"])
                    # An explicit mapping writes a live connection: its key
                    # file is checked before the UPDATE.
                    _check_import_service_account_key(
                        ec["connection_type"], plaintext, ec.get("display_name"),
                    )
                    await _override_imported_connection(
                        tenant_db, project_id, target_conn_id, ec, system_fernet.encrypt(plaintext),
                        label="connection override",
                    )
                continue

            match_key = (ec["display_name"], ec["connection_type"])
            matched = existing_conns.get(match_key)
            if matched:
                conn_id_remap[export_id] = str(matched.id)
                retained_conn_ids.add(str(matched.id))
                if (
                    override_connections
                    and has_creds
                    and "credentials" in ec
                ):
                    plaintext = _open_portable_secret(passphrase_fernet, ec["credentials"])
                    # A name/type auto-match writes the same live row.
                    _check_import_service_account_key(
                        ec["connection_type"], plaintext, ec.get("display_name"),
                    )
                    await _override_imported_connection(
                        tenant_db, project_id, matched.id, ec, system_fernet.encrypt(plaintext),
                        label="connection auto-match",
                    )
                continue

            if has_creds and "credentials" in ec:
                plaintext = _open_portable_secret(passphrase_fernet, ec["credentials"])
                # Fable FINDING-2 (F-014-01): sanitize the final imported
                # config bag after applying the non-secret cost-cap default.
                # An imported bundle is user input like the connection form.
                _check_import_service_account_key(
                    ec["connection_type"], plaintext, ec.get("display_name"),
                )
                new_conn = ProjectConnection(
                    project_id=project_id,
                    display_name=ec["display_name"],
                    connection_type=ec["connection_type"],
                    config=sanitise_imported_config(
                        seed_new_connection_cost_cap(ec["connection_type"], ec.get("config", {})),
                        label="connection",
                        name=ec.get("display_name"),
                    ),
                    encrypted_credentials=system_fernet.encrypt(plaintext),
                )
                tenant_db.add(new_conn)
                await tenant_db.flush()
                conn_id_remap[export_id] = str(new_conn.id)
            elif mode == "create":
                # Bug-5265: credentialless bundles (the default export) can
                # round-trip into a new project by creating placeholder
                # connections with no credentials. The admin must configure
                # real credentials before queries will work, but the import
                # itself succeeds and preserves the model topology.
                # Bug-10551: mark it as the placeholder it is, then sanitize
                # the final bag before it reaches plaintext JSONB.
                new_conn = ProjectConnection(
                    project_id=project_id,
                    display_name=ec["display_name"],
                    connection_type=ec["connection_type"],
                    config=sanitise_imported_config(
                        {
                            **seed_new_connection_cost_cap(ec["connection_type"], ec.get("config", {})),
                            "unconfigured": True,
                            "import_placeholder": True,
                        },
                        label="credentialless connection",
                        name=ec.get("display_name"),
                    ),
                    encrypted_credentials=b"",
                )
                tenant_db.add(new_conn)
                await tenant_db.flush()
                conn_id_remap[export_id] = str(new_conn.id)
                warnings.append(make_import_warning(
                    code="project_import.connection_deferred",
                    params={"connection": str(ec["display_name"])},
                    detail=(
                        f"Connection '{ec['display_name']}' "
                        f"({ec['connection_type']}) created with deferred "
                        "credentials; configure real credentials before "
                        f"querying (export id={export_id})."
                    ),
                ))
            else:
                raise ProjectImportError(
                    f"Connection '{ec['display_name']}' "
                    f"({ec['connection_type']}) has no match in target and "
                    f"bundle has no credentials to create it. Provide a "
                    f"connection_mapping entry for id={export_id}."
                )

    elif normalised_mapping:
        # Bug-6296: the bundle omits a connections section (e.g. a model-only
        # or connections-excluded export), but the caller still supplied a
        # connection_mapping. The old code silently ignored it here, leaving
        # conn_id_remap empty — so every model DataSource that referenced an
        # exported connection id surfaced as an "unmapped connections" import
        # failure, rendering such bundles effectively unimportable. Apply the
        # mapping so models rehydrate onto the caller-nominated target
        # connections. Validate every target belongs to this project (same
        # clean-error contract as the connections-present path).
        existing_ids_q = await tenant_db.execute(
            select(ProjectConnection.id).where(
                ProjectConnection.project_id == project_id
            )
        )
        pre_existing_conn_ids = {str(cid) for cid in existing_ids_q.scalars().all()}
        _validate_connection_mapping_ownership(
            mapping_target_ids, pre_existing_conn_ids
        )
        conn_id_remap.update(applied_mapping)
        retained_conn_ids.update(applied_mapping.values())

    # Each model's sources are checked against the destination connection
    # types they will actually bind to, including auto-matched and created ones.
    destination_connection_types: dict[str, str] = {}
    if conn_id_remap:
        destination_ids = {UUID(value) for value in conn_id_remap.values()}
        destination_connection_types = await lock_destination_connectors(
            tenant_db, project_id, destination_ids,
        )
        _validate_connection_mapping_ownership(
            set(conn_id_remap.values()), set(destination_connection_types),
        )

    _check_source_bindings(bundle, included, conn_id_remap, destination_connection_types)

    # ---------------------------------------------------------------
    # Step 4b: Prune orphan connections (replace mode only)
    # ---------------------------------------------------------------
    # F-020-01: the step-3 ProjectConnection delete was deferred so that
    # mapping/auto-match in step 4 could resolve against the live pre-existing
    # rows. Now delete only those pre-existing connections that were NOT
    # retained by a mapping or auto-match. The Model delete already cascaded
    # away every DataSource/DataTarget, so these orphans carry no incoming
    # FK references. New models bind to retained or freshly-created
    # connections via conn_id_remap.
    if mode == "replace":
        if "connections" in included:
            orphan_ids = pre_existing_conn_ids - retained_conn_ids
            if orphan_ids:
                await tenant_db.execute(
                    delete(ProjectConnection).where(
                        ProjectConnection.id.in_([UUID(o) for o in orphan_ids])
                    )
                )
                await tenant_db.flush()
        else:
            # Bug-7308: No connections section in the bundle. Treat absent
            # ``connections`` exactly like every other absent optional section
            # (settings, ACL, agent config): PRESERVE all existing target
            # connections.  The prior code did a clean-slate delete of all
            # connections minus retained ones, which was DATA-LOSS when the
            # administrator intentionally excluded connections from the export
            # (e.g. to avoid transporting topology).  Models are already
            # rebound via conn_id_remap if a connection_mapping was supplied;
            # the connections themselves stay untouched.
            pass

    # ---------------------------------------------------------------
    # Step 5a: LLM Configs (must precede Models so llm_config_id FK resolves)
    # ---------------------------------------------------------------
    llm_id_remap: dict[str, str] = {}

    if "llm_configs" in included:
        for lc in bundle.get("llm_configs", []):
            old_id = lc["id"]
            new_id = uuid.uuid4()
            llm_id_remap[old_id] = str(new_id)
            # Bug-8259: the LLM provider config bag is the same plaintext-JSONB
            # class as the connection one, and import is the same bypass of the
            # schema-level gate, so it gets the same strip.
            lc_config = sanitise_imported_config(
                lc.get("config", {}),
                label="LLM provider",
                name=lc.get("display_name"),
            )
            if old_id in operator_warnings:
                lc_config = dict(lc_config)
                lc_config.pop("use_operator", None)
            new_llm = LLMProviderConfig(
                id=new_id,
                project_id=project_id,
                provider=lc["provider"],
                display_name=lc["display_name"],
                base_url=lc.get("base_url"),
                model_name=lc["model_name"],
                max_tokens=lc.get("max_tokens"),
                temperature=lc.get("temperature", 0.2),
                timeout_seconds=lc.get("timeout_seconds", 60),
                config=lc_config,
            )
            if (
                has_creds
                and "api_key" in lc
                and passphrase_fernet
                and system_fernet
            ):
                plaintext = _open_portable_secret(passphrase_fernet, lc["api_key"])
                new_llm.encrypted_api_key = system_fernet.encrypt(plaintext)
            tenant_db.add(new_llm)
        await tenant_db.flush()

    # ---------------------------------------------------------------
    # Step 5a.25: Project conformed-dimension identities.  They are inserted
    # once per project; every model snapshot uses the shared id map allocated
    # before the first mutation above.
    # ---------------------------------------------------------------
    if conformed_id_remap:
        async with model_write_lock_exempt(
            tenant_db,
            "project import: create conformed identities before model rehydration",
        ):
            for old_identity_id, new_identity_id in conformed_id_remap.items():
                name, display_name = conformed_metadata[old_identity_id]
                if not isinstance(name, str) or not name.strip():
                    raise ProjectImportError(
                        f"ConformedDimension {old_identity_id} has invalid metadata"
                    )
                # The owner FK is deferred: the owning model is created below.
                new_owner = model_id_remap.get(conformed_owner.get(old_identity_id, ""))
                tenant_db.add(
                    ConformedDimension(
                        id=UUID(new_identity_id),
                        project_id=project_id,
                        owner_model_id=UUID(new_owner) if new_owner else None,
                        name=name,
                        display_name=display_name,
                    )
                )
            await tenant_db.flush()

    # ---------------------------------------------------------------
    # Step 5b: Models
    # ---------------------------------------------------------------
    # Bug-5267: pre-check for model slug collisions before any Model
    # rows are created. Without this, two models mapping to the same
    # slug surface as a raw IntegrityError on flush.
    _final_slugs: list[str] = []
    for _ms in bundle.get("models", []) or []:
        _old = _ms.get("model", {}).get("slug", "")
        _final_slugs.append(
            (model_slug_overrides or {}).get(_old, _old)
        )
    _seen_slugs: dict[str, int] = {}
    for _idx, _slug in enumerate(_final_slugs):
        if _slug in _seen_slugs:
            raise ProjectImportError(
                f"Model slug collision: models at positions "
                f"{_seen_slugs[_slug]} and {_idx} both resolve to "
                f"slug '{_slug}'. Adjust model_slug_overrides to "
                f"avoid duplicates."
            )
        _seen_slugs[_slug] = _idx

    models_requiring_deploy: list[str] = []
    persona_slug_map: dict[str, str] = {}

    # Bug-5725: collect existing slugs in this project so
    # insert_model_with_slug_retry can resolve collisions race-safely.
    existing_slug_set = await _project_model_slugs(tenant_db, project_id)

    for model_snap in bundle.get("models", []):
        snap_model = model_snap.get("model", {})
        old_model_id = snap_model.get("id", "")
        old_slug = snap_model.get("slug", "")
        new_slug = (model_slug_overrides or {}).get(old_slug, old_slug)

        new_model_id = UUID(model_id_remap[old_model_id])

        # Bug-7623 R2: the live shape and every version snapshot of THIS model
        # must re-key their PKs through ONE shared map so a source id maps to the
        # SAME new id everywhere. A revert to an imported version preserves live
        # governance and aggregates and re-attaches them BY ID; without shared
        # ids the re-attach would drop CLS tag links (fail-open), detach RLS
        # rules, replace KPI governance, and retire/duplicate aggregates/targets.
        # Seed the per-model map with the project-wide identity map.  The
        # generic snapshot rewriter then remaps nested binding ids and all
        # model-local references while preserving one destination identity
        # across every participating model.
        model_pk_map: dict[str, str] = dict(project_pk_map)
        model_pk_map.update(llm_id_remap)

        # History is rewritten separately by insert_model_versions with this
        # same identity map. It is not live state; traversing it here builds
        # another full rewritten history that rehydrate_into_live never uses.
        rewritten, missing = prepare_snapshot_for_import(
            {key: value for key, value in model_snap.items() if key != "model_versions"},
            new_model_id=new_model_id,
            shared_pk_map=model_pk_map,
            connection_mapping=conn_id_remap,
            allow_cross_model_semantic=True,
        )
        if missing:
            raise ProjectImportError(
                f"Model '{old_slug}': unmapped connections: "
                f"{', '.join(missing)}"
            )

        rewritten.setdefault("model", {})
        if snap_model.get("display_name"):
            rewritten["model"]["display_name"] = snap_model["display_name"]

        # Bug-6291: apply persona slug overrides to the snapshot BEFORE
        # rehydration so that _insert_personas validates the final slug,
        # not the original.  This mirrors how model slug overrides are
        # applied before insert_model_with_slug_retry.
        if persona_slug_overrides:
            for p in rewritten.get("personas", []) or []:
                old_p_slug = p.get("slug", "")
                new_p_slug = persona_slug_overrides.get(old_p_slug)
                if new_p_slug:
                    persona_slug_map[old_p_slug] = new_p_slug
                    p["slug"] = new_p_slug

        # Bug-5725: use the race-safe slug retry utility (SAVEPOINT +
        # retry on unique violation) instead of a raw Model insert.
        # The returned model may have a different slug if a concurrent
        # import grabbed the candidate between our pre-check and insert.
        new_model, final_slug = await insert_model_with_slug_retry(
            tenant_db,
            project_id=project_id,
            base_slug=new_slug,
            existing_slugs=existing_slug_set,
            display_name=snap_model.get("display_name", new_slug),
            new_model_id=new_model_id,
            replaced_slugs=replaced_slugs,
        )
        new_slug = final_slug
        rewritten["model"]["slug"] = new_slug

        # Bug-7982 R7: DELIBERATE non-holder. This rehydrates into a model created in THIS transaction, so no other writer can reference it yet and there is nothing to serialise against. Declared explicitly so the runtime write guard does not report (and thereby drown out) a benign wholesale rebuild.
        async with model_write_lock_exempt(
            tenant_db, "import: wholesale rebuild into a model created in this transaction"
        ):
            aggregates_not_imported = await rehydrate_into_live(
                new_model_id,
                rewritten,
                tenant_db,
                actor=actor,
                # Preparation already bound live sources and targets. A destination
                # may itself be an export key during same-project replacement.
                llm_id_remap=llm_id_remap,
                force_aggregate_pending=True,
                force_pocket_stale=True,
                preserve_destination_seed=True,
                # Project bundle recipes are staged once from their
                # project-scoped section after all model snapshots; do not
                # upsert the copy carried by each model during this loop.
                restore_shared_calculations=False,
                import_warnings=warnings,
            )
        extend_known_import_warnings(
            warnings,
            aggregate_not_imported_warnings(new_slug, aggregates_not_imported),
        )

        if model_snap.get("model_versions"):
            # Bug-7623: on a NEW-format (v2+) bundle each version carries its own
            # snapshot; persist it (restorable) after rebinding portable refs via
            # the same connection remap used for the live shape. On an OLD-format
            # (v1) bundle no per-version snapshot exists, so every version
            # honest-degrades to a non-restorable placeholder (H2 preserved).
            await insert_model_versions(
                new_model_id, model_snap["model_versions"], tenant_db,
                bundle_carries_version_snapshots=carries_version_snapshots,
                connection_mapping=conn_id_remap,
                llm_id_remap=llm_id_remap,
                model_slug=new_slug,
                shared_pk_map=model_pk_map,
                import_warnings=warnings,
            )

        exported_dvid = model_snap.get("exported_deployed_version_id")
        if exported_dvid:
            models_requiring_deploy.append(new_slug)
            # Bug-6295: imported history rows are non-servable placeholders
            # (snapshot_unavailable). Deploy-latest resolves the highest
            # authentic version, so without an authentic version above the
            # placeholders the model would be undeployable (the deploy
            # validator rejects the {} snapshot). Append one real, deployable
            # version of the live shape, but leave publication to the existing
            # explicit deploy operation. Import reports ``redeploy_required``
            # and must not make the imported model queryable before that action.
            pinned_for_model: list[dict[str, Any]] = []
            for position in current_pinned_positions.get(str(old_model_id), []):
                recipe = rewritten_pinned_semantic_recipes[position]
                program = recipe.get("semantic_program")
                if not isinstance(program, dict):
                    continue
                home_measure = next((
                    measure for measure in rewritten.get("measures") or []
                    if isinstance(measure, dict)
                    and str(measure.get("semantic_program_id")) == str(recipe.get("id"))
                    and is_composite(measure)
                ), None)
                home_linked = home_measure is not None
                if not home_linked and not any(
                    str(operand.get("model_id")) == str(new_model_id)
                    for operand in program.get("operands", [])
                    if isinstance(operand, dict)
                ):
                    raise ProjectImportError(
                        f"Model '{old_slug}' pinned shared calculation "
                        f"{recipe.get('id')!r} does not include that model as "
                        "an operand"
                    )
                pinned = {
                    key: deepcopy(value)
                    for key, value in recipe.items()
                    if key not in {"steps", "combine", "home_measure_id"}
                }
                if home_measure is not None:
                    pinned["home_measure_id"] = str(home_measure["id"])
                pinned_for_model.append(pinned)
            await append_authentic_import_version(
                new_model_id,
                tenant_db,
                summary=f"Imported {new_slug} (current shape)",
                created_by=actor or "import",
                # Top-level project recipes are staged after every model loop;
                # pass the remapped model copy so the authentic deployed
                # snapshot cannot lose its pinned shared calculations merely
                # because the editable rows are not live yet.
                semantic_programs=pinned_for_model,
            )
            # The authentic version is intentionally saved but undeployed.
            # ``deploy_model`` owns the publication pointer, deploy epoch,
            # cache invalidation, and related publish hooks.  Do not activate
            # it here while the response still requires explicit redeploy.

    # Preview and execution use the same installed mapping set. Mere presence
    # in history does not consume a mapping that was never applied.
    unused_mapping_keys = [key for key in normalised_mapping if key not in applied_mapping]
    if unused_mapping_keys:
        warnings.append(make_import_warning(
            code="project_import.connection_mapping_unused",
            params={"count": len(unused_mapping_keys)},
            detail=_unused_connection_mapping_warning_detail(unused_mapping_keys),
        ))

    # ---------------------------------------------------------------
    # Step 6 (now 5a): LLM Configs moved before Models — see above.
    # ---------------------------------------------------------------

    # ---------------------------------------------------------------
    # Step 7: Project Settings
    # ---------------------------------------------------------------
    if "project_settings" in included:
        for key, value in project_settings.items():
            if key in git_tokens:
                value = {**value, "encrypted_token": git_tokens[key]}
            tenant_db.add(
                ProjectSetting(
                    project_id=project_id,
                    key=key,
                    value_json=value,
                    updated_by=actor,
                )
            )
        await tenant_db.flush()

    extend_known_import_warnings(warnings, operator_warnings.values())
    for warning in operator_warnings.values():
        for model_id in model_id_remap.values():
            await record_alert(
                tenant_db, model_id=UUID(model_id), severity="warning", category="import",
                title="Imported language model provider needs credentials", detail=warning.detail,
            )

    jit_warning = await _jit_default_role_warning(
        tenant_db, imported_jit_role, excluding_project_id=project_id,
    )
    if jit_warning:
        extend_known_import_warnings(warnings, (jit_warning,))
        model_ids = (await tenant_db.scalars(
            select(Model.id).where(Model.project_id == project_id)
        )).all()
        if not model_ids:
            # Model Health belongs to a model. A settings-only import can
            # still affect sign-in for the tenant's other models.
            model_ids = (await tenant_db.scalars(
                select(Model.id).order_by(Model.id).with_for_update(read=True, key_share=True)
            )).all()
        for model_id in model_ids:
            await record_alert(
                tenant_db, model_id=model_id, severity="warning", category="import",
                title="Imported default sign-in role needs review", detail=jit_warning.detail,
            )

    # ---------------------------------------------------------------
    # Step 8: Agent Config
    # ---------------------------------------------------------------
    rubric_id_remap: dict[str, str] = {}

    # Bug-6290: skip creation when the shape is the empty placeholder
    # emitted by the serialiser for projects with no agent config.
    # Without this guard, every no-agent-config round-trip creates a
    # phantom ProjectAgentConfig row populated only with DB defaults.
    _ac_raw = bundle.get("agent_config") if "agent_config" in included else None
    _has_agent_content = bool(
        _ac_raw
        and (
            _ac_raw.get("config")
            or _ac_raw.get("models")
            or _ac_raw.get("model_contexts")
            or _ac_raw.get("judge_rubrics")
        )
    )
    if _has_agent_content:
        ac = _ac_raw

        # 8a: Judge rubrics
        for rub in ac.get("judge_rubrics", []):
            old_id = rub["id"]
            new_id = uuid.uuid4()
            rubric_id_remap[old_id] = str(new_id)
            tenant_db.add(
                AgentJudgeRubric(
                    id=new_id,
                    project_id=project_id,
                    name=rub["name"],
                    sections=rub.get("sections", []),
                )
            )
        await tenant_db.flush()

        # 8b: ProjectAgentConfig
        config_data = ac.get("config", {})
        pac_kwargs: dict[str, Any] = {"project_id": project_id}
        # _validate_bundle has checked these values against the settings API's model.
        for field in _IMPORTED_AGENT_SETTINGS:
            if field in config_data:
                pac_kwargs[field] = config_data[field]

        # Omitted mode uses the server default; an explicit mode is validated.
        if "judge_mode" in config_data:
            pac_kwargs["judge_mode"], _ = coerce_imported_judge_mode(config_data["judge_mode"])

        # Bug-8411 — the event subscription travels with the URL; without it
        # an imported project silently reverts to "all events". It is handled
        # separately from the plain copy loop above because a bundle is
        # untyped input and this column has a fail-OPEN reader: the Codex
        # cross-family gate showed that an imported JSON STRING (say
        # "turn.feedback", which reads as "only feedback please") is not a
        # list, so `agent_event_subscribed` fell through to its
        # deliver-everything branch and the receiver got every conversation
        # event the operator had deselected. Validate through the SAME shared
        # primitive the config API uses, and on rejection restore nothing and
        # tell the importing admin -- same channel and same posture as the
        # imported-signing-secret check below, because a server log is not an
        # admin-visible signal.
        if "webhook_event_filters" in config_data:
            try:
                pac_kwargs["webhook_event_filters"] = (
                    validate_agent_event_filters(
                        config_data["webhook_event_filters"]
                    )
                )
            except InvalidAgentEventFilters as exc:
                logger.warning(
                    "Imported webhook_event_filters for project %s rejected "
                    "(%s) -- leaving the subscription at its default rather "
                    "than restoring an unreadable value.",
                    project_id, exc,
                )
                warnings.append(make_import_warning(
                    code="project_import.webhook_subscription_reset",
                    params={},
                    detail=(
                        "Agent webhook event subscription was not restored "
                        f"({exc}). The webhook will send every agent event until "
                        "you set the subscription again in project settings."
                    ),
                ))

        providers = llm_id_remap
        if mode == "replace" and "llm_configs" not in included and project_id == destination_id:
            providers = {value: value for value in available_llm_ids}
        missing_refs: list[ImportWarningResponse] = []
        resolved, allowed_models, contexts = _resolve_agent_references(
            ac, model_id_remap, providers, rubric_id_remap, missing_refs,
        )
        pac_kwargs.update(resolved)
        extend_known_import_warnings(warnings, missing_refs)
        for warning in missing_refs:
            for target in model_id_remap.values():
                await record_alert(
                    tenant_db, model_id=UUID(target), severity="warning", category="import",
                    title="Imported agent settings need review", detail=warning.detail,
                )

        if has_creds and config_data.get("webhook_signing_secret") is not None:
            plaintext = _open_portable_secret(
                passphrase_fernet, config_data["webhook_signing_secret"],
            )
            # Bug-8350 R2 MED-3 — project import previously restored a
            # decrypted webhook_signing_secret with NO strength validation,
            # falsifying this whole lane's fix's implicit assumption that a
            # weak/predictable secret is unreachable through the app: every
            # in-app path (auto-generation in agent_config.py,
            # rotate-secret) only ever produces one via
            # ``generate_signing_secret`` (``secrets.token_urlsafe(32)``,
            # ~43 chars of real entropy), but a hand-crafted or
            # externally-authored import bundle could carry
            # ``webhook_signing_secret: "abc123"`` and it would sail
            # straight through, undetected, into a live tenant. Apply the
            # same two checks dispatch time already applies (rejects
            # placeholders — Bug-5951's ``is_valid_signing_secret``) PLUS a
            # minimum-length floor mirroring ``JWT_SECRET_KEY``'s own
            # startup validation in ``shared/config/settings.py`` (>= 32
            # chars) — a placeholder-list check alone cannot catch an
            # arbitrary short string that isn't literally "changeme".
            # Never silently strengthen or reject the whole import over
            # this: drop the weak secret and leave the field unset, which
            # ``is_valid_signing_secret`` already fail-closes dispatch on
            # (Bug-8349) — the receiver was never going to be able to trust
            # a guessable secret anyway, and the modeller can rotate to a
            # real one from the UI.
            #
            # ``plaintext`` is BYTES (Fernet.decrypt's return type), but
            # ``is_valid_signing_secret`` compares against a frozenset of
            # ``str`` placeholders (``stripped.lower() in
            # _PLACEHOLDER_SECRETS``) — a bytes/str comparison never matches
            # regardless of content, so passing bytes straight through would
            # silently defeat the placeholder half of this check (every
            # bytes value would look "valid"). Decode explicitly for the
            # checks; a non-UTF-8 payload is itself not a usable HMAC
            # secret, so treat a decode failure the same as "too weak".
            try:
                plaintext_str = plaintext.decode("utf-8")
            except UnicodeDecodeError:
                plaintext_str = ""
            if is_valid_signing_secret(plaintext_str) and len(plaintext_str) >= _MIN_IMPORTED_WEBHOOK_SECRET_LEN:
                pac_kwargs["webhook_signing_secret"] = system_fernet.encrypt(
                    plaintext
                )
            else:
                logger.warning(
                    "Imported webhook_signing_secret for project %s failed "
                    "the minimum strength check (placeholder or under %d "
                    "characters) -- discarding it rather than restoring a "
                    "weak secret. The agent webhook stays refused-unsigned "
                    "until a modeller rotates the secret from the UI.",
                    project_id, _MIN_IMPORTED_WEBHOOK_SECRET_LEN,
                )
                # Bug-8350 R2 MED-3 follow-up (fresh-reviewer finding) — a
                # server log is not an admin-visible signal. webhook_url IS
                # restored a few lines above (it is not gated on this
                # check), so post-import the project looks fully
                # configured while every agent event is silently refused
                # and parked in the DLQ. import_project already returns a
                # `warnings` list used for less consequential situations
                # (a skipped access binding, a deferred connection
                # credential) — use the same channel here so the importing
                # admin actually sees it in the API response.
                warnings.append(make_import_warning(
                    code="project_import.webhook_secret_not_restored",
                    params={},
                    detail=(
                        "Agent webhook signing secret was not restored: the "
                        "imported secret is a placeholder or shorter than "
                        f"{_MIN_IMPORTED_WEBHOOK_SECRET_LEN} characters. Agent "
                        "webhooks will be refused (not sent) until you rotate "
                        "the secret and re-configure the receiver."
                    ),
                ))

        tenant_db.add(ProjectAgentConfig(**pac_kwargs))
        await tenant_db.flush()

        # 8c: ProjectAgentModel rows
        for allowed_id in allowed_models:
            tenant_db.add(ProjectAgentModel(project_id=project_id, model_id=allowed_id))
        await tenant_db.flush()

        # 8d: ProjectAgentModelContext rows
        for context_id, amc in contexts:
            tenant_db.add(
                ProjectAgentModelContext(
                    project_id=project_id,
                    model_id=context_id,
                    model_overview=amc.get("model_overview"),
                    analytical_capabilities=amc.get(
                        "analytical_capabilities"
                    ),
                    abbreviation_conflict_rules=amc.get(
                        "abbreviation_conflict_rules"
                    ),
                    example_questions=amc.get("example_questions", []),
                    calendar_aliases=amc.get("calendar_aliases", []),
                    dimension_aliases=amc.get("dimension_aliases", []),
                    derived_at=_imported_agent_context_derived_at(amc),
                )
            )
        await tenant_db.flush()

    # ---------------------------------------------------------------
    # Step 9: Cross-model recipes
    # ---------------------------------------------------------------
    if "cross_model_recipes" in included:
        async with model_write_lock_exempt(
            tenant_db,
            "project import: create shared calculations after model rehydration",
        ):
            for rec in rewritten_cross_model_recipes:
                values = {
                    "project_id": project_id,
                    "name": rec["name"],
                    "description": rec.get("description"),
                    "parameters": rec.get("parameters", []),
                    "steps": rec.get("steps", []),
                    "combine": rec.get("combine"),  # ExprNode tree or None (Bug-5346)
                    "semantic_program": rec.get("semantic_program"),
                    "notes": rec.get("notes"),
                }
                remapped_id = rec.get("id")
                if remapped_id:
                    try:
                        values["id"] = UUID(str(remapped_id))
                    except (ValueError, TypeError, AttributeError) as exc:
                        raise ProjectImportError(
                            f"cross_model_recipe id is not a UUID: {remapped_id!r}"
                        ) from exc
                tenant_db.add(ProjectCrossModelRecipe(**values))
            await tenant_db.flush()

        from shared.semantic.model_validator import SHARED_CALCULATION, shared_calculation_reason

        for rec in (*rewritten_cross_model_recipes, *rewritten_pinned_semantic_recipes):
            program = rec.get("semantic_program")
            if program is None:
                continue
            reason = await shared_calculation_reason(
                tenant_db, project_id, program, kind=SHARED_CALCULATION,
            )
            if reason:
                raise ProjectImportError(f"Calculation '{rec['name']}': {reason}")

    # ---------------------------------------------------------------
    # Step 10: Access bindings
    # ---------------------------------------------------------------
    if "access_bindings" in included:
        # A binding names its model by the exported slug; a slug override only
        # renames the destination model, so it never joins this lookup.
        model_slug_to_new_id: dict[str, UUID] = {}
        for model_snap in bundle["models"]:
            old_slug = model_snap.get("model", {}).get("slug", "")
            old_id = model_snap.get("model", {}).get("id", "")
            new_id = model_id_remap.get(old_id)
            if new_id:
                model_slug_to_new_id[old_slug] = UUID(new_id)

        local_users_q = await tenant_db.execute(select(LocalUser.email))
        known_emails = {row[0] for row in local_users_q.all()}

        for ab in bundle.get("access_bindings", []):
            user_id = ab["user_identity"]
            if user_id not in known_emails:
                warnings.append(make_import_warning(
                    code="project_import.access_binding_user_missing",
                    params={"user": str(user_id)},
                    detail=(
                        f"access_binding skipped: user '{user_id}' not found "
                        "in target tenant"
                    ),
                ))
                continue
            model_id_val: Optional[UUID] = None
            if ab.get("model_slug") is not None:
                model_id_val = model_slug_to_new_id.get(ab["model_slug"])
                if model_id_val is None:
                    warnings.append(make_import_warning(
                        code="project_import.access_binding_model_missing",
                        params={"model": str(ab["model_slug"])},
                        detail=(
                            "access_binding skipped: model_slug "
                            f"'{ab['model_slug']}' not found"
                        ),
                    ))
                    continue
            tenant_db.add(
                UserAccessBinding(
                    user_identity=canonical_user_identity(user_id),
                    role=ab["role"],
                    project_id=project_id,
                    model_id=model_id_val,
                    # Bug-6599: preserve provenance across export/import.
                    # Legacy bundles (pre-Bug-6303) carry no "source"; default
                    # to "manual" so no imported grant is ever treated as
                    # SSO-managed (and thus auto-revocable) without evidence.
                    source=ab.get("source", "manual"),
                )
            )
        await tenant_db.flush()

    # ---------------------------------------------------------------
    # Step 10b: Guarantee the importing user an admin binding (F-021-04, F2b)
    # ---------------------------------------------------------------
    # Mirror create_project's ATOMIC creator-admin binding. Under the F-021-04
    # hard cutover a project with no binding for a caller denies them, and a
    # bootstrap-era export can carry ZERO access_bindings — so restoring only the
    # bundle's bindings above (Step 10, skipped entirely when the bundle omits the
    # section) would import a project that locks out every ordinary user AND
    # leaves the importer no admin binding to run the repair op from. This makes
    # import a project-CREATING path that, like create_project, never yields a
    # project the importer cannot govern. Idempotent: skip if the bundle already
    # granted the importer project-scoped admin; upgrade a lower project-scoped
    # role to admin; otherwise create the admin binding. Runs regardless of
    # whether "access_bindings" was in the bundle. Skipped for the non-human
    # default actor (internal/seed contexts have no human owner to guarantee) AND
    # for any 'service:<principal>' actor (F1): the route gate is human-only, but
    # this is defence in depth — a service identity must never receive a persisted
    # admin binding. Such a junk binding both violates the human-only contract and
    # permanently defeats the binding-less repair op (which 409s when ANY binding
    # exists). Embed actors carry no reserved prefix and cannot be detected here;
    # they are rejected at the route gate (require_tenant_admin / forbid_embed_user).
    if importer:
        importer_identity = canonical_user_identity(importer)
        existing_importer_binding = (
            await tenant_db.execute(
                select(UserAccessBinding).where(
                    user_identity_matches(
                        UserAccessBinding.user_identity, importer_identity
                    ),
                    UserAccessBinding.project_id == project_id,
                    UserAccessBinding.model_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        if existing_importer_binding is None:
            tenant_db.add(
                UserAccessBinding(
                    user_identity=importer_identity,
                    role="admin",
                    project_id=project_id,
                    model_id=None,
                    source="manual",
                )
            )
        elif existing_importer_binding.role != "admin":
            existing_importer_binding.role = "admin"
        await tenant_db.flush()

    # ---------------------------------------------------------------
    # Build response
    # ---------------------------------------------------------------
    post_import_actions = _post_import_actions_for_bundle(
        bundle, models_requiring_deploy=models_requiring_deploy
    )

    return {
        "project_id": str(project_id),
        "project_slug": target_slug,
        "id_map": {
            "models": model_id_remap,
            "connections": conn_id_remap,
            "personas": persona_slug_map,
            "llm_configs": llm_id_remap,
            "judge_rubrics": rubric_id_remap,
        },
        "models_imported": len(bundle.get("models", [])),
        "models_requiring_deploy": models_requiring_deploy,
        "post_import_actions": post_import_actions,
        "warnings": normalize_import_warnings(
            warnings, source="project_import"
        ),
    }


async def preview_project_import(
    bundle: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    mode: str = "create",
    project_slug_override: str | None = None,
    project_display_name_override: str | None = None,
    model_slug_overrides: dict[str, str] | None = None,
    persona_slug_overrides: dict[str, str] | None = None,
    connection_mapping: dict[str, str] | None = None,
    override_connections: bool = False,
    system_fernet: Fernet | None = None,
    passphrase_fernet: Fernet | None = None,
    actor: str = _IMPORT_ACTOR_DEFAULT,
) -> dict[str, Any]:
    """Dry run: the plan, with every refusal and warning of the import itself.

    The plan reads what would be deleted and created. The import then runs in a
    savepoint that is always rolled back, inside the dry-run write fence, so the
    preview and the import apply one set of checks and nothing is kept. A Git
    token reset is reported as a warning here; the import still needs it
    acknowledged. The caller rolls back its transaction afterwards, which ends
    the locks the import took.
    """
    plan = await plan_project_import(
        bundle, tenant_db, mode=mode,
        project_slug_override=project_slug_override,
        project_display_name_override=project_display_name_override,
        model_slug_overrides=model_slug_overrides,
        persona_slug_overrides=persona_slug_overrides,
        connection_mapping=connection_mapping,
    )
    savepoint = await tenant_db.begin_nested()
    try:
        with dry_run_write_fence():
            result = await import_project(
                bundle, tenant_db, mode=mode,
                project_slug_override=project_slug_override,
                project_display_name_override=project_display_name_override,
                model_slug_overrides=model_slug_overrides,
                persona_slug_overrides=persona_slug_overrides,
                connection_mapping=connection_mapping,
                override_connections=override_connections,
                acknowledge_git_credential_reset=True,
                system_fernet=system_fernet,
                passphrase_fernet=passphrase_fernet,
                actor=actor,
            )
    finally:
        await savepoint.rollback()
    return {
        **plan,
        "post_import_actions": result["post_import_actions"],
        "warnings": result["warnings"],
    }
