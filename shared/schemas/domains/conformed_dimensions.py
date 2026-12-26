"""Contracts for explicit project conformed-dimension declarations.

The project identity and its bindings are intentionally small. Existing
Dimension, HierarchyLevel and ModelColumn rows own keys, types and hierarchy
meaning; the query matcher owns exact roll-up eligibility.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from ._base import OrmBase


def _non_blank(value: str, field_name: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{field_name} must not be blank")
    return value


class FactGroupDimensionBindingCreate(BaseModel):
    """Bind one existing model Dimension to one existing FactGroup."""

    fact_group_id: uuid.UUID
    dimension_id: uuid.UUID


class FactGroupDimensionBindingUpdate(BaseModel):
    fact_group_id: Optional[uuid.UUID] = None
    dimension_id: Optional[uuid.UUID] = None


class FactGroupDimensionBindingResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    fact_group_id: uuid.UUID
    fact_group_name: Optional[str] = None
    dimension_id: uuid.UUID
    dimension_name: Optional[str] = None
    conformed_dimension_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class ConformedDimensionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    bindings: list[FactGroupDimensionBindingCreate] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _non_blank(value, "name")

    @model_validator(mode="after")
    def _unique_groups(self) -> "ConformedDimensionCreate":
        group_ids = [binding.fact_group_id for binding in self.bindings]
        if len(group_ids) != len(set(group_ids)):
            raise ValueError("bindings must contain one entry per FactGroup")
        return self


class ConformedDimensionUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    bindings: Optional[list[FactGroupDimensionBindingCreate]] = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: Optional[str]) -> Optional[str]:
        return _non_blank(value, "name") if value is not None else None

    @model_validator(mode="after")
    def _unique_groups(self) -> "ConformedDimensionUpdate":
        if self.bindings is not None:
            group_ids = [binding.fact_group_id for binding in self.bindings]
            if len(group_ids) != len(set(group_ids)):
                raise ValueError("bindings must contain one entry per FactGroup")
        return self


class ConformedDimensionResponse(OrmBase):
    id: uuid.UUID
    project_id: uuid.UUID
    # Owning model (project.model.object); None when the owner was deleted.
    owner_model_id: Optional[uuid.UUID] = None
    owner_model_slug: Optional[str] = None
    name: str
    display_name: Optional[str] = None
    bindings: list[FactGroupDimensionBindingResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ConformedDimensionCandidate(BaseModel):
    """One dimension of the current model, assessed against the reference binding."""

    dimension_id: uuid.UUID
    dimension_name: str
    column_name: str
    data_type: str
    type_match: bool
    level_match: Optional[bool] = None
    overlap: Optional[float] = None
    matched_values: Optional[int] = None
    sampled_values: Optional[int] = None
    name_hint: bool = False
    notes: list[str] = Field(default_factory=list)


class ConformedDimensionCandidates(BaseModel):
    """Ranked mapping candidates; the rank uses data evidence only, never names."""

    conformed_dimension_id: uuid.UUID
    reference_model_id: uuid.UUID
    reference_dimension_id: uuid.UUID
    reference_dimension_name: str
    reference_column_name: str
    candidates: list[ConformedDimensionCandidate] = Field(default_factory=list)
