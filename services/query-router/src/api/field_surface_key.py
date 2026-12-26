"""The cache key of one caller's governed field surface (Bug-13188).

A cached field list is kept until something its governed build reads changes,
so the key holds every such input, read live on each request:

* the deployment: deployed version and deploy epoch (a revert keeps the
  version id and moves the epoch);
* the caller: user, roles, groups, claims, tenant;
* the resolved persona and everything of it the build reads: id, allow-lists
  (with their no-access flags), default filters, row-security bypass, the
  hidden-field view, and the columns its data-tag restrictions withhold;
* row security: enabled rule definitions and their mapping-table bindings;
* the user-defined attributes that are invalid now (Bug-13189);
* the connection type of each model source, which decides the dialect the
  probes are written and refused in;
* the request's fact-group choices.

Persona assignment and persona existence are resolved before this key on
every request, so a removed assignment or persona never reaches the cache.
Aggregates are not an input: they change speed, never validity (Bug-10957).
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select

from shared.db.models import ModelTable, RowSecurityRule
from shared.security.persona_resolver import persona_allowed_ids
from src.security import Principal


async def _row_security_state(db: Any, model_id: Any) -> list[dict[str, Any]]:
    """Fingerprint live policy inputs without compiling for an arbitrary source.

    A model can protect several connectors at once. The governed field probes
    bind and validate each policy in its actual source/fact-group context; the
    cache key only needs to change whenever those inputs change. Principal
    attributes are already part of the key, so retaining every enabled rule is
    conservative and does not duplicate the compiler's applicability rules.
    """
    rows = await db.execute(
        select(
            *RowSecurityRule.__table__.columns,
            ModelTable.source_id.label("mapping_source_id"),
            ModelTable.physical_name.label("mapping_physical_name"),
        )
        .outerjoin(ModelTable, ModelTable.id == RowSecurityRule.mapping_table_id)
        .where(RowSecurityRule.model_id == model_id, RowSecurityRule.is_enabled.is_(True))
        .order_by(RowSecurityRule.id)
    )
    return [dict(row) for row in rows.mappings().all()]


def principal_hash(principal: Principal) -> str:
    return hashlib.sha256(
        json.dumps({
            "user": principal.user_identity,
            "roles": sorted(principal.roles),
            "groups": sorted(principal.groups),
            "claims": principal.claims,
            "unmatched_role_coverage_exempt": principal.unmatched_role_coverage_exempt,
        }, sort_keys=True, default=str).encode()
    ).hexdigest()


async def field_surface_key(
    db: Any, *, current_user: Any, model: Any, persona: Any | None,
    principal: Principal, include_hidden: bool,
    fact_group_id: str | None, model_fact_groups: dict[str, str] | None,
) -> tuple[tuple[str, ...], Any]:
    """The key and the deployed shape it was read against."""
    from src.api import field_surface as field_surface_mod

    restricted_ids = await router._persona_restricted_column_ids(persona, db)
    policy: dict[str, Any] = {
        "restricted_columns": sorted(restricted_ids),
        "measure_ids": sorted(str(x) for x in (persona_allowed_ids(persona, "measure") or [])) if persona else [],
        "dimension_ids": sorted(str(x) for x in (persona_allowed_ids(persona, "dimension") or [])) if persona else [],
        "hierarchy_ids": sorted(str(x) for x in (persona_allowed_ids(persona, "hierarchy") or [])) if persona else [],
        "default_filters": persona.default_filters if persona else {},
        "bypass_row_security": bool(persona.bypass_row_security) if persona else False,
    }
    source_types = await dialect_resolution.model_source_connection_types(db, model.id)
    policy["rls"] = await _row_security_state(db, model.id)
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    policy["invalid_attribute_fields"] = sorted(
        await field_surface_mod._fields_over_invalid_attributes(db, shape) if shape is not None else {}
    )
    policy["source_connection_types"] = [
        list(row) for row in source_types
    ]
    policy_hash = hashlib.sha256(
        json.dumps(policy, sort_keys=True, default=str).encode()
    ).hexdigest()
    key = (
        str(current_user.tenant_id), str(model.id),
        str(model.deployed_version_id),
        str(getattr(model, "deploy_epoch", 0)),
        str(persona.id) if persona else "", policy_hash,
        principal_hash(principal), str(include_hidden),
        str(fact_group_id or ""), json.dumps(model_fact_groups or {}, sort_keys=True),
        str(getattr(model, "security_epoch", 0)),
    )
    return key, shape


# Imported last, like field_surface: tests patch these owners by module.
from src.rewrite import dialect_resolution
from src.routing import router
from src.semantic import snapshot_resolver
