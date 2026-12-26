"""Nonexecuting recorded-workload probes owned by the query router."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID
from hashlib import sha256
import json
import logging
from time import time

import httpx
from pydantic import BaseModel, Field, StrictBool, TypeAdapter, model_serializer

from shared.auth.service_principal import (
    SCOPE_WORKLOAD_BIND,
    create_service_access_token, current_service_scopes,
)
from shared.config.settings import get_settings
from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER, lookup_deadline
from shared.security.predicate_compiler import Principal

logger = logging.getLogger(__name__)


def agent_suggestion_fingerprint(model_id, grain: list[str], measures: list[str]) -> str:
    """The suggestion producer's existing identity, separate from report history.

    Publication recognises the exact validated aggregate shape by this identity.
    A suggestion has no executed request or policy subject to replay; its field
    changes are handled by the ordinary model-definition impact owner.
    """
    shape = {"model_id": str(model_id), "grain": sorted(set(grain)),
             "measures": sorted(set(measures))}
    return sha256(("agent_suggestion:" + json.dumps(shape, sort_keys=True)).encode()).hexdigest()


def is_agent_suggestion_workload(row) -> bool:
    """Identify validated suggestion intent independently of source executions."""
    return row.persona_id is None and row.query_fingerprint == agent_suggestion_fingerprint(
        row.model_id, row.requested_grain or [], row.requested_measures or [],
    )


def serialized_workload_principal(principal: Principal | None) -> dict[str, Any] | None:
    """Record the existing policy subject, never its bearer or service identity."""
    return TypeAdapter(Principal).dump_python(principal, mode="json") if principal is not None else None


class WorkloadEmbedScope(BaseModel):
    """Non-secret grants from the authenticated embed session, never its JWT."""

    token_id: str | None
    expires_at: int | None
    project_ids: list[str] | None
    model_ids: list[str] | None
    capabilities: list[str]


class WorkloadCaller(BaseModel):
    """Authenticated evidence for the existing session and persona owners.

    Kept separately from the policy subject: a named RLS role is not the
    caller's RBAC tier, binding identity or authenticated persona lock. No
    bearer or service scope is recorded here. Service authority is resolved
    afresh from the typed policy when reconstructed.
    """

    user_id: str
    email: str
    tenant_id: str
    role: str | None
    roles: list[str]
    persona_id: str | None
    kind: Literal["user", "embed", "service"]
    service_principal: str | None = None
    kpi_model_id: UUID | None = None
    token_version: int | None = None
    account_id: UUID | None = None
    embed_scope: WorkloadEmbedScope | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        record = handler(self)
        if self.kpi_model_id is None:
            record.pop("kpi_model_id", None)
        if self.account_id is None:
            record.pop("account_id", None)
        return record

    @classmethod
    def from_user(cls, user) -> WorkloadCaller | None:
        from shared.auth.middleware import CurrentEmbedUser, CurrentServiceUser

        if user is None:
            return None
        return cls(user_id=user.user_id, email=user.email, tenant_id=user.tenant_id,
                   role=user.role, roles=sorted(user.roles), persona_id=getattr(user, "persona_id", None),
                   kind="embed" if isinstance(user, CurrentEmbedUser) else
                        "service" if isinstance(user, CurrentServiceUser) else "user",
                   service_principal=getattr(user, "service_principal", None),
                   kpi_model_id=getattr(user, "kpi_model_id", None),
                   token_version=getattr(user, "token_version", None),
                   account_id=getattr(user, "account_id", None),
                   embed_scope=WorkloadEmbedScope(
                       token_id=user.token_id, expires_at=user.expires_at, project_ids=user.project_ids,
                       model_ids=user.model_ids, capabilities=user.capabilities,
                   ) if isinstance(user, CurrentEmbedUser) else None)

    def as_user(self):
        from shared.auth.middleware import CurrentEmbedUser, CurrentServiceUser, CurrentUser

        if self.kind == "embed":
            if (self.embed_scope is None or not self.embed_scope.token_id
                    or self.embed_scope.expires_at is None or self.embed_scope.expires_at <= time()):
                raise ValueError("Recorded embed scope and revocation evidence are unavailable")
            user = CurrentEmbedUser(user_id=self.user_id, email=self.email, tenant_id=self.tenant_id,
                                    persona_id=self.persona_id, rls_role=self.role,
                                    **self.embed_scope.model_dump())
            user.roles = self.roles
            return user
        if self.kind == "service":
            if self.service_principal is None:
                raise ValueError("Recorded service identity is unavailable")
            return CurrentServiceUser(principal=self.service_principal, tenant_id=self.tenant_id,
                                      role=self.role, kpi_model_id=self.kpi_model_id,
                                      scopes=current_service_scopes(
                                          principal=self.service_principal, role=self.role,
                                      ))
        return CurrentUser(user_id=self.user_id, email=self.email, tenant_id=self.tenant_id,
                           role=self.role, roles=self.roles, token_version=self.token_version,
                           account_id=self.account_id)

    async def resolve_user(self, *, db=None, system_db=None):
        """Revalidate recorded authority through the ordinary session owner."""
        from fastapi import HTTPException
        from shared.auth.middleware import _validate_embed_session, _validate_regular_session

        user = self.as_user()
        denied = HTTPException(status_code=403, detail="Recorded account authority is no longer valid")
        if self.kind == "user":
            await _validate_regular_session(user, {"token_version": self.token_version}, denied,
                                            db=db, system_db=system_db)
        elif self.kind == "embed":
            await _validate_embed_session(user, denied, unavailable_exc=HTTPException(
                status_code=503, detail="Recorded embed revocation authority is unavailable",
            ), system_db=system_db)
        return user


WILDCARD_PERSONA_DENIED_IDENTITY = "persona_denied:OBJECT_NOT_AVAILABLE"


class RenameBindingReference(BaseModel):
    name: str
    expected_measure_id: UUID | None = None


class RecordedWorkload(BaseModel):
    query: str
    persona_id: UUID | None = None
    protocol: str = "jdbc"
    dialect: str = "postgres"
    fact_group_id: str | None = None
    relation_aliases: dict[str, str] = Field(default_factory=dict)
    principal: Principal | None = None
    caller: WorkloadCaller | None = None
    required_measure_ids: list[UUID] = Field(default_factory=list, exclude_if=lambda ids: not ids)
    rename_references: list[RenameBindingReference] = Field(default_factory=list, exclude_if=lambda refs: not refs)
    check_wildcard_projection: bool = Field(default=False, exclude_if=lambda value: not value)
    check_public_persona: bool = Field(default=False, exclude_if=lambda value: not value)


class WorkloadBindRequest(BaseModel):
    model_id: UUID
    version_id: UUID
    deploy_epoch: int
    snapshot: dict[str, Any]
    queries: list[RecordedWorkload]
    include_binding_identities: bool = False
    rename_governance_digest: str | None = Field(default=None, exclude_if=lambda value: value is None)


def workload_governance_digest(governance: dict[str, Any]) -> str:
    return sha256(json.dumps(governance, sort_keys=True).encode()).hexdigest()


class WorkloadBindResponse(BaseModel):
    verdicts: list[StrictBool]
    binding_identities: list[str | None] | None = None
    required_measures_checked: Literal[True] | None = Field(
        default=None, exclude_if=lambda checked: checked is None,
    )
    rename_references_checked: Literal[True] | None = Field(
        default=None, exclude_if=lambda checked: checked is None,
    )
    wildcard_projections_checked: Literal[True] | None = Field(
        default=None, exclude_if=lambda checked: checked is None,
    )


async def probe_recorded_workloads(tenant_id: str, body: WorkloadBindRequest) -> WorkloadBindResponse:
    """Bind a selected publication in bounded requests, without its locks.

    A transport failure is not a bind verdict: abort the publication rather
    than erase valid demand because a peer is unavailable.
    """
    settings = get_settings()
    token = create_service_access_token(
        principal="model-service-deploy", tenant_id=tenant_id,
        scopes=[SCOPE_WORKLOAD_BIND],
    )
    verdicts = []
    identities = [] if body.include_binding_identities else None
    batch_size = settings.WORKLOAD_BIND_BATCH_SIZE
    async with httpx.AsyncClient(timeout=settings.WORKLOAD_BIND_TIMEOUT_SECONDS) as client:
        for offset in range(0, len(body.queries), batch_size):
            batch = body.model_copy(update={"queries": body.queries[offset:offset + batch_size]})
            response = await client.post(
                f"{settings.QUERY_ROUTER_URL}/api/v1/internal/workload-bind",
                json=batch.model_dump(mode="json"),
                headers={
                    "Authorization": f"Bearer {token}",
                    NAMED_SET_DEADLINE_HEADER: str(lookup_deadline(settings.WORKLOAD_BIND_TIMEOUT_SECONDS)),
                },
            )
            response.raise_for_status()
            checked = WorkloadBindResponse.model_validate(response.json())
            if len(checked.verdicts) != len(batch.queries):
                raise ValueError("Workload bind response has an incorrect verdict count")
            if any(query.required_measure_ids for query in batch.queries) and not checked.required_measures_checked:
                raise ValueError("Workload bind response has no measure identity verdict")
            if any(query.rename_references for query in batch.queries) and not checked.rename_references_checked:
                raise ValueError("Workload bind response has no reference identity verdict")
            if any(query.check_wildcard_projection for query in batch.queries) and not checked.wildcard_projections_checked:
                raise ValueError("Workload bind response has no wildcard projection verdict")
            if identities is not None:
                if checked.binding_identities is None or len(checked.binding_identities) != len(batch.queries):
                    raise ValueError("Workload bind response has missing binding identities")
                identities.extend(checked.binding_identities)
            verdicts.extend(checked.verdicts)
    return WorkloadBindResponse(verdicts=verdicts, binding_identities=identities)
