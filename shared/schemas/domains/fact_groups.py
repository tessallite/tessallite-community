"""FactGroup membership contracts for the existing model table catalogue."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from ._base import OrmBase
from .aggregates_security import JoinCreate
from .models_sources import ModelTableCreate


_SLUG_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _slug_for_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    if not slug:
        raise ValueError("name must contain at least one letter or digit")
    if slug[0].isdigit():
        slug = f"_{slug}"
    return slug[:128]


def _validate_slug(value: str) -> str:
    value = value.strip().lower()
    if not _SLUG_RE.fullmatch(value):
        raise ValueError(
            "slug must start with a letter or underscore and contain only "
            "lowercase letters, digits, and underscores"
        )
    return value


class FactGroupTableBindingCreate(BaseModel):
    model_table_id: uuid.UUID


class FactGroupTableBindingResponse(OrmBase):
    id: uuid.UUID
    fact_group_id: uuid.UUID
    model_table_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class FactGroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=128)
    table_bindings: list[FactGroupTableBindingCreate] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _validate_slug(value)

    @model_validator(mode="after")
    def _derive_and_check_ids(self) -> "FactGroupCreate":
        if self.slug is None:
            self.slug = _slug_for_name(self.name)
        table_ids = [binding.model_table_id for binding in self.table_bindings]
        if len(table_ids) != len(set(table_ids)):
            raise ValueError("table_bindings must not contain duplicate model_table_id values")
        return self


class FactGroupUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=128)
    table_bindings: Optional[list[FactGroupTableBindingCreate]] = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _validate_slug(value)

    @model_validator(mode="after")
    def _check_ids(self) -> "FactGroupUpdate":
        if self.table_bindings is not None:
            table_ids = [binding.model_table_id for binding in self.table_bindings]
            if len(table_ids) != len(set(table_ids)):
                raise ValueError(
                    "table_bindings must not contain duplicate model_table_id values"
                )
        return self


class FactGroupResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    name: str
    slug: str
    table_bindings: list[FactGroupTableBindingResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# Fact-group assistant (revival plan Lane 3a; one-transaction apply Bug-10504)
# ---------------------------------------------------------------------------

#: Bug-10487: ``option`` and ``evidence`` are the editor's own record of what it
#: applied. Nothing gates on them (they are logged as reported by the client),
#: but they are stored, so each is bounded.
MAX_DECISION_PAYLOAD_BYTES = 64 * 1024

#: Upper bound on the writes one assistant option may carry.
MAX_ASSISTANT_OPERATIONS = 200


class _AssistantDecisionFields(BaseModel):
    item_key: str = Field(min_length=1, max_length=64)
    item_kind: str = Field(min_length=1, max_length=64)
    option_code: str = Field(min_length=1, max_length=64)
    option: dict[str, Any] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)


class AssistantDecisionCreate(_AssistantDecisionFields):
    @field_validator("option", "evidence")
    @classmethod
    def _bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, default=str).encode("utf-8")) > MAX_DECISION_PAYLOAD_BYTES:
            raise ValueError(f"must be at most {MAX_DECISION_PAYLOAD_BYTES} bytes as JSON")
        return value


class AssistantDecisionResponse(_AssistantDecisionFields):
    id: uuid.UUID
    decided_by: str
    decided_at: Optional[str] = None


#: A table created earlier in the same apply is named ``@<ref>``; any other
#: table is its model-table id.
AssistantRef = Annotated[str, StringConstraints(pattern=r"^@[a-z0-9_]{1,32}$")]
AssistantTableRef = Union[uuid.UUID, AssistantRef]


class AssistantTableBinding(BaseModel):
    model_table_id: AssistantTableRef


class AssistantCreateTableAlias(BaseModel):
    """``POST .../sources/{source_id}/tables`` with ``alias_of_table_id``."""

    op: Literal["create_table_alias"]
    ref: AssistantRef
    source_id: uuid.UUID
    table: ModelTableCreate


class AssistantJoin(JoinCreate):
    left_table_id: AssistantTableRef  # type: ignore[assignment]
    right_table_id: AssistantTableRef  # type: ignore[assignment]


class AssistantCreateJoin(BaseModel):
    """``POST .../joins``; either side may be a table created by this apply."""

    op: Literal["create_join"]
    join: AssistantJoin
    copy_population_from_join_id: uuid.UUID | None = None


class AssistantDeleteJoin(BaseModel):
    """``DELETE .../joins/{join_id}``."""

    op: Literal["delete_join"]
    join_id: uuid.UUID


class AssistantCreateFactGroup(BaseModel):
    """``POST .../fact-groups``."""

    op: Literal["create_fact_group"]
    name: str = Field(min_length=1, max_length=255)
    table_bindings: list[AssistantTableBinding] = Field(default_factory=list)


class AssistantUpdateFactGroup(BaseModel):
    """``PATCH .../fact-groups/{group_id}`` replacing its table bindings."""

    op: Literal["update_fact_group"]
    group_id: uuid.UUID
    table_bindings: list[AssistantTableBinding]


class AssistantDeleteFactGroup(BaseModel):
    """``DELETE .../fact-groups/{group_id}``."""

    op: Literal["delete_fact_group"]
    group_id: uuid.UUID
    confirmed_binding_ids: list[uuid.UUID] | None = None


AssistantOperation = Annotated[
    Union[
        AssistantCreateTableAlias,
        AssistantCreateJoin,
        AssistantDeleteJoin,
        AssistantCreateFactGroup,
        AssistantUpdateFactGroup,
        AssistantDeleteFactGroup,
    ],
    Field(discriminator="op"),
]


class AssistantApplyRequest(BaseModel):
    """One assistant option: every write it needs, applied all-or-nothing, and
    the acceptance record stored in the same transaction (Bug-10504)."""

    decision: AssistantDecisionCreate
    operations: list[AssistantOperation] = Field(
        default_factory=list, max_length=MAX_ASSISTANT_OPERATIONS,
    )

    @model_validator(mode="after")
    def _refs_defined_once(self) -> "AssistantApplyRequest":
        refs = [op.ref for op in self.operations if isinstance(op, AssistantCreateTableAlias)]
        if len(refs) != len(set(refs)):
            raise ValueError("each created table ref must be unique within one apply")
        return self


class AssistantApplyResponse(BaseModel):
    decision: AssistantDecisionResponse
    #: ``@ref`` -> id of each table the apply created.
    created_tables: dict[str, uuid.UUID] = Field(default_factory=dict)


ASSISTANT_APPLY_STEP_FAILED = "assistant_apply_step_failed"


class AssistantApplyError(BaseModel):
    """``detail`` of a failed apply. Nothing was saved (``changed`` is false):
    the whole option was rolled back."""

    code: Literal["assistant_apply_step_failed"] = ASSISTANT_APPLY_STEP_FAILED
    message: str
    step: int = Field(description="1-based position of the failed write")
    step_count: int
    operation: str
    target: str = Field(description="Names of the objects the failed write touched")
    reason: str
    reason_status: int
    changed: bool = False
    fact_group_binding_ids: list[uuid.UUID] | None = None
