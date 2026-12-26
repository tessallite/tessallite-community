"""Whether a source orders text as a DAX answer does (Bug-13175).

The gateway answers DAX ``TOPN`` and orders the rows itself, comparing text
without letter case as Analysis Services does (owner answer 12). It may let the
source cut a TOPN (``ORDER BY ... LIMIT n``) only when the source would choose
the same rows. For text keys that is measured, never assumed (constitution
4.17): the source connection's behaviour profile must show that it groups and
orders text that way (``shared.connection_behaviour.orders_text_ignoring_case``),
and each key's column must use the database default collation the profile
describes (``own_collation_fields``). Anything not proven answers False, and
the gateway cuts the answer in memory, which is exact.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from shared.auth import project_access
from shared.auth.middleware import CurrentUser, enforce_model_scope, require_capability
from shared.connection_scope import resolve_endpoint_connection
from shared.db import session as db_session
from shared.type_family import BOOLEAN, DATETIME, NUMERIC, type_family
from src.api import governed_query, query_parameters
from src.api.governed_query import _effective_security_column_owners
from src.api.query_contracts import DeployedSnapshotConflict, ExecuteRequest
from src.security import Principal
from src.security.persona_gate import resolve_execution_persona

logger = logging.getLogger(__name__)

router = APIRouter(tags=["query"])

_NON_TEXT_FAMILIES = frozenset({NUMERIC, DATETIME, BOOLEAN})


class TextOrderRequest(BaseModel):
    model_id: str
    persona_id: Optional[str] = None
    expected_deployed_version_id: Optional[str] = None
    fact_group_id: Optional[str] = Field(default=None, min_length=1)
    model_fact_groups: Optional[dict[str, str]] = None
    model_personas: Optional[dict[str, str]] = None
    statement: str
    fields: list[str] = Field(min_length=1)


class TextOrderResponse(BaseModel):
    ignores_case: bool
    reason: str


def grouped_text_fields(bound: Any, fields: list[str]) -> list[str] | None:
    """The bound names of ``fields``, or None unless each is a text dimension
    the statement groups by (a TOPN the source cuts groups by every key)."""
    types = getattr(bound, "dim_type_by_name", None) or {}
    grouped = [getattr(d, "name", None) for d in getattr(bound, "resolved_dimensions", None) or []]
    names = []
    for field in fields:
        matches = [name for name in grouped if name == field] or [
            name for name in grouped if name and name.casefold() == field.casefold()
        ]
        if len(matches) != 1 or type_family(types.get(matches[0])) in _NON_TEXT_FAMILIES:
            return None
        names.append(matches[0])
    return names


async def text_order_verdict(bound: Any, fields: list[str], db: Any, connection: Any) -> tuple[bool, str]:
    """Whether ``connection`` orders the bound text ``fields`` as DAX does, and why."""
    from shared.connection_behaviour import orders_text_ignoring_case
    from src.routing.cross_connection_parity import own_collation_fields

    names = grouped_text_fields(bound, fields)
    if names is None:
        return False, "a key is not a grouped text field of the statement"
    if not orders_text_ignoring_case(connection):
        return False, "the source's measured profile does not order text ignoring letter case"
    own = await own_collation_fields(bound, names, db, connection)
    if own:
        return False, "text fields " + ", ".join(own) + " use their own column collation"
    return True, "the source orders these text fields ignoring letter case, as DAX does"


@router.post("/explain/text-order", response_model=TextOrderResponse)
async def explain_text_order(
    body: TextOrderRequest,
    current_user: CurrentUser = Depends(require_capability("query")),
) -> TextOrderResponse:
    """Bind ``statement`` without running it and judge its source's text order."""
    import src.api.routed_execution as routed_execution

    enforce_model_scope(current_user, body.model_id)
    principal = Principal.from_current_user(current_user)
    async for db in db_session.get_tenant_db(current_user.tenant_id):
        model = await project_access.load_authorized_model(
            db, current_user, model_id=body.model_id, min_role="viewer", service_scope_verified=True,
        )
        if body.expected_deployed_version_id is not None and (
            model.deployed_version_id is None
            or str(model.deployed_version_id) != body.expected_deployed_version_id
        ):
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        persona = await resolve_execution_persona(
            db, current_user=current_user, model_id=body.model_id, requested_persona_id=body.persona_id,
        )
        persona_id = str(persona.id) if persona else None
        request = ExecuteRequest(
            model_id=body.model_id, persona_id=body.persona_id, raw_query=body.statement,
            protocol="jdbc", fact_group_id=body.fact_group_id,
            model_fact_groups=body.model_fact_groups, model_personas=body.model_personas,
        )
        try:
            await query_parameters._bind_query_parameters(
                request, db, persona_id, persona=persona, principal=principal,
                allow_live_named_list_evaluation=False,
            )
            preparation = await governed_query._prepare_governed_query(
                query_parameters._parse(request), request, db, principal=principal, persona_id=persona_id,
                persona=persona, user_identity=principal.user_identity,
                tenant_id=current_user.tenant_id, current_user=current_user, read_only=True,
            )
            bound = preparation.bound
            source = await routed_execution._resolve_query_source(
                bound.model.id, db, bound=bound,
                security_column_owners=_effective_security_column_owners(
                    preparation.compiled_rls, preparation.persona,
                ),
            )
            connection = await resolve_endpoint_connection(
                db, source, expected_project_id=bound.model.project_id,
            )
        except HTTPException as exc:
            if isinstance(exc, DeployedSnapshotConflict) or exc.status_code >= 500:
                raise
            # A refused bind proves nothing; the governed execution reports it.
            return TextOrderResponse(ignores_case=False, reason="the statement was not bound")
        except ValueError:
            # Missing or cross-project connection row (connection_scope).
            return TextOrderResponse(ignores_case=False, reason="the source connection was not resolved")
        ignores_case, reason = await text_order_verdict(bound, body.fields, db, connection)
        logger.info("DAX text order for model %s: %s (%s)", body.model_id, ignores_case, reason)
        return TextOrderResponse(ignores_case=ignores_case, reason=reason)
    raise HTTPException(status_code=500, detail="DB session exhausted")
