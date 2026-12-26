"""Auto-split from pydantic_models.py — Hierarchies"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError,
    field_validator, model_validator,
)

from ..measure_formats import (
    HIERARCHY_TIME_CALCS as _HIERARCHY_TIME_CALCS,
    HIERARCHY_TIME_UNITS as _HIERARCHY_TIME_UNITS,
    MEASURE_FORMAT_TOKENS as _MEASURE_FORMAT_TOKENS,
    TIME_VARIANT_NAMES as _TIME_VARIANT_NAMES,
)

from shared.semantic.calendar_types import normalize_calendar_type
from shared.semantic.period_key_encoding import ENCODINGS as _KEY_ENCODINGS

from ._base import OrmBase

# ---------------------------------------------------------------------------
# Hierarchies
# ---------------------------------------------------------------------------

_DEFAULT_TIME_DESCRIPTION = (
    "The model's default time hierarchy. Only a time hierarchy may be the "
    "default, and a model has at most one: choosing one clears the others."
)

# The roles a hierarchy level attribute may take. ``display`` supplies the
# member caption, ``filter`` marks an extra filterable attribute, and
# ``comparison`` is the level's comparison value: the value that is the same
# for corresponding members under different parents, read by time comparisons.
# The database check ``ck_hierarchy_level_attributes_role`` holds the same set.
LEVEL_ATTRIBUTE_ROLES: tuple[str, ...] = ("display", "filter", "comparison")
COMPARISON_ROLE = "comparison"


def declared_period_date(date_config: Any) -> tuple[uuid.UUID, str] | None:
    """Read the optional period-date reference stored in a hierarchy."""
    if date_config is None:
        return None
    if not isinstance(date_config, dict):
        raise ValueError("date_config must be an object")
    if "source_attribute_id" not in date_config and "source_attribute_source" not in date_config:
        return None
    source = date_config.get("source_attribute_source", "physical_column")
    if source not in ("physical_column", "user_defined_attribute"):
        raise ValueError("The period date source_attribute_source must be physical_column or user_defined_attribute.")
    raw_id = date_config.get("source_attribute_id")
    message = "The period date source_attribute_id must be a lowercase, hyphenated UUID."
    if not isinstance(raw_id, str):
        raise ValueError(message)
    try:
        attribute_id = uuid.UUID(raw_id)
    except ValueError as exc:
        raise ValueError(message) from exc
    if raw_id != str(attribute_id):
        raise ValueError(message)
    return attribute_id, source


def week_level_detail(calendar_type: str | None, levels: list[tuple[str | None, str]]) -> dict[str, Any] | None:
    """The first week that does not fit the declared calendar and the levels above it."""
    calendar = normalize_calendar_type(calendar_type) or "standard"
    previous_unit, previous_name = None, ""
    has_year = False
    for unit, name in levels:
        if unit == "week":
            if calendar not in ("iso_week", "retail_445"):
                return {
                    "reason_key": "hierarchies.healthIssue.weekLevelCalendarReason",
                    "reason_params": {"level": name, "calendar": calendar},
                    "reason": (
                        f"Level '{name}' is a week, but calendar type '{calendar}' does not number weeks: "
                        "an ISO week belongs under its ISO year, never under a calendar or fiscal year. "
                        "Remove the week level, or use the ISO Week or Retail 4-4-5 calendar type."
                    ),
                }
            if not has_year:
                return {
                    "reason_key": "hierarchies.healthIssue.weekLevelNoYearReason",
                    "reason_params": {"level": name},
                    "reason": (
                        f"Level '{name}' is a week with no year level above it: week numbers repeat every "
                        "year. Keep the year level above the week."
                    ),
                }
            if calendar == "iso_week" and previous_unit != "year":
                return {
                    "reason_key": "hierarchies.healthIssue.weekLevelNotUnderYearReason",
                    "reason_params": {"level": name, "between": previous_name},
                    "reason": (
                        f"Level '{name}' is an ISO week, which sits directly under its ISO year. "
                        f"Remove level '{previous_name}' between them."
                    ),
                }
        has_year = has_year or unit == "year"
        previous_unit, previous_name = unit, name
    return None


def level_attributes_error(attributes: list[dict[str, Any]], *, key_table_id: object) -> str | None:
    """H3 for resolved level attributes, shared by authoring and snapshots.

    Callers supply each attribute's identity, role, name, owning table and
    whether it backs a model dimension. This rule decides structural validity;
    visibility remains with binding over the caller's model.
    """
    seen: set[str] = set()
    comparison_seen = False
    for attribute in attributes:
        role, name = attribute["role"], attribute["name"]
        if role not in LEVEL_ATTRIBUTE_ROLES:
            return f"Unsupported level attribute role '{role}'"
        identity = str(attribute["attribute_id"])
        if identity in seen:
            return (
                f"Attribute '{name}' is chosen twice for this level. "
                "An attribute takes one role on a level: choose different "
                "attributes for the caption and the comparison value."
            )
        seen.add(identity)
        if role == COMPARISON_ROLE:
            if comparison_seen:
                return "A level has at most one comparison value."
            comparison_seen = True
            if key_table_id is None or str(attribute["table_id"]) != str(key_table_id):
                return (
                    f"The comparison value '{name}' must be an "
                    "attribute of the table of the level's key."
                )
            if not attribute["published"]:
                return (
                    f"The comparison value '{name}' is not a field "
                    "of the model. Publish it as a field first; it can be hidden."
                )
    return None


def _require_nonblank_name(value: str) -> str:
    if not value.strip():
        raise ValueError("Name must contain a non-whitespace character.")
    return value


HierarchyName = Annotated[str, StringConstraints(min_length=1, max_length=255), AfterValidator(_require_nonblank_name)]
HIERARCHY_NAME_ADAPTER = TypeAdapter(HierarchyName)


def _require_supplied_name(value: str | None) -> str:
    if value is None:
        raise ValueError("Name must not be null.")
    return value


# Updates may omit the name, but an explicitly supplied name must be valid.
_UpdatedHierarchyName = Annotated[HierarchyName | None, AfterValidator(_require_supplied_name)]


class HierarchyCreate(BaseModel):
    name: HierarchyName
    type: str = Field(description="explicit | date_embedded | segment")
    dimension_kind: Optional[str] = Field(default=None, description="time | geo | entity")
    description: Optional[str] = None
    segment_config: Optional[dict[str, Any]] = None
    date_config: Optional[dict[str, Any]] = None
    calendar_type: Optional[str] = Field(default=None, description="standard | fiscal | iso_week | retail_445 | hijri | thai_buddhist (legacy 'iso' accepted, normalised to iso_week)")
    fiscal_year_start_month: Optional[int] = Field(default=None, description="1-12, required when calendar_type is fiscal")
    is_default_time: bool = Field(default=False, description=_DEFAULT_TIME_DESCRIPTION)


class HierarchyUpdate(BaseModel):
    name: _UpdatedHierarchyName = None
    type: Optional[str] = Field(default=None, description="explicit | date_embedded | segment")
    dimension_kind: Optional[str] = Field(default=None, description="time | geo | entity")
    description: Optional[str] = None
    segment_config: Optional[dict[str, Any]] = None
    date_config: Optional[dict[str, Any]] = None
    calendar_type: Optional[str] = Field(default=None, description="standard | fiscal | iso_week | retail_445 | hijri | thai_buddhist (legacy 'iso' accepted, normalised to iso_week)")
    fiscal_year_start_month: Optional[int] = Field(default=None, description="1-12, required when calendar_type is fiscal")
    is_default_time: Optional[bool] = Field(default=None, description=_DEFAULT_TIME_DESCRIPTION)


class HierarchyAttributeRef(BaseModel):
    id: uuid.UUID
    name: str
    table_id: uuid.UUID
    table_name: str
    data_type: str
    source: str = Field(description="physical_column | user_defined_attribute")


class HierarchyLevelAttributeCreate(BaseModel):
    attribute_id: uuid.UUID
    attribute_source: str = Field(description="physical_column | user_defined_attribute")
    role: str = Field(description="display | filter | comparison")


class HierarchyLevelAttributeResponse(BaseModel):
    id: uuid.UUID
    attribute: HierarchyAttributeRef
    role: str


def _validate_time_unit(value: Optional[str]) -> Optional[str]:
    if value is None or value == "":
        return value
    if value not in _HIERARCHY_TIME_UNITS:
        raise ValueError(
            f"time_unit must be one of {sorted(_HIERARCHY_TIME_UNITS)}; got {value!r}"
        )
    return value


def _validate_time_calcs(value: Optional[list[str]]) -> Optional[list[str]]:
    if not value:
        return value
    bad = [t for t in value if t not in _HIERARCHY_TIME_CALCS]
    if bad:
        raise ValueError(
            f"allowed_time_calcs contains unknown tokens {bad!r}; "
            f"valid values are {sorted(_HIERARCHY_TIME_CALCS)}"
        )
    return value


def _validate_key_encoding(value: Optional[str]) -> Optional[str]:
    if value is None or value == "":
        return None
    if value not in _KEY_ENCODINGS:
        raise ValueError(f"key_encoding must be one of {sorted(_KEY_ENCODINGS)}; got {value!r}")
    return value


class HierarchyLevelCreate(BaseModel):
    name: HierarchyName
    ordinal: int = Field(ge=0)
    key_attribute_id: uuid.UUID
    key_attribute_source: str = Field(description="physical_column | user_defined_attribute")
    description: Optional[str] = None
    time_unit: Optional[str] = Field(default=None, description="year|half|quarter|month|week|day|hour|none")
    allowed_time_calcs: list[str] = Field(default_factory=list)
    attributes: list[HierarchyLevelAttributeCreate] = Field(default_factory=list)
    key_encoding: Optional[str] = Field(
        default=None,
        description="Declared period-key encoding (Bug-10719); see shared/semantic/period_key_encoding.py",
    )

    @field_validator("time_unit")
    @classmethod
    def _check_time_unit(cls, v: Optional[str]) -> Optional[str]:
        return _validate_time_unit(v)

    @field_validator("key_encoding")
    @classmethod
    def _check_key_encoding(cls, v: Optional[str]) -> Optional[str]:
        return _validate_key_encoding(v)

    @field_validator("allowed_time_calcs")
    @classmethod
    def _check_time_calcs(cls, v: list[str]) -> list[str]:
        return _validate_time_calcs(v) or []


class HierarchyLevelUpdate(BaseModel):
    name: _UpdatedHierarchyName = None
    ordinal: Optional[int] = Field(default=None, ge=0)
    key_attribute_id: Optional[uuid.UUID] = None
    key_attribute_source: Optional[str] = Field(default=None, description="physical_column | user_defined_attribute")
    description: Optional[str] = None
    time_unit: Optional[str] = None
    allowed_time_calcs: Optional[list[str]] = None
    attributes: Optional[list[HierarchyLevelAttributeCreate]] = None
    # Sent as null to clear a declaration; omitted to keep it (subject to the
    # key/unit clearing rule in the API).
    key_encoding: Optional[str] = None

    @field_validator("time_unit")
    @classmethod
    def _check_time_unit(cls, v: Optional[str]) -> Optional[str]:
        return _validate_time_unit(v)

    @field_validator("key_encoding")
    @classmethod
    def _check_key_encoding(cls, v: Optional[str]) -> Optional[str]:
        return _validate_key_encoding(v)

    @field_validator("allowed_time_calcs")
    @classmethod
    def _check_time_calcs(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        return _validate_time_calcs(v)


class HierarchyLevelResponse(BaseModel):
    id: uuid.UUID
    name: str
    ordinal: int
    key_attribute: HierarchyAttributeRef | None
    key_dimension_ids: list[uuid.UUID] | None = None
    key_dimension_name: str | None = None
    has_display_attribute: bool | None = None
    data_type: str | None = None
    attributes: list[HierarchyLevelAttributeResponse] = Field(default_factory=list)
    description: Optional[str] = None
    time_unit: Optional[str] = None
    allowed_time_calcs: list[str] = Field(default_factory=list)
    key_encoding: Optional[str] = None


class HierarchySummaryResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    name: str
    type: str
    dimension_kind: Optional[str] = None
    description: Optional[str]
    calendar_type: Optional[str] = None
    fiscal_year_start_month: Optional[int] = None
    is_default_time: bool = False
    level_count: int
    level_names: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class HierarchyDetailResponse(OrmBase):
    id: uuid.UUID
    model_id: uuid.UUID
    name: str
    type: str
    dimension_kind: Optional[str] = None
    description: Optional[str]
    segment_config: Optional[dict[str, Any]]
    date_config: Optional[dict[str, Any]]
    # Published time variants whose date matches (true) or is independent of
    # (false) this hierarchy. Missing entries give no dependency evidence.
    period_measure_matches: dict[str, bool] = Field(default_factory=dict)
    calendar_type: Optional[str] = None
    fiscal_year_start_month: Optional[int] = None
    is_default_time: bool = False
    levels: list[HierarchyLevelResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class HierarchyReorderRequest(BaseModel):
    level_ids_in_order: list[uuid.UUID] = Field(default_factory=list)


class HierarchyGenerateDateRequest(BaseModel):
    name: HierarchyName
    source_attribute_id: uuid.UUID
    source_attribute_source: str = Field(
        default="physical_column",
        description="physical_column | user_defined_attribute",
    )
    template: str = Field(description="y_m_d | y_q_m_d | y_h_q_m_d | y_w_d | y_m_w_d")
    description: Optional[str] = None
    calendar_type: Optional[str] = Field(
        default=None,
        description="standard | fiscal | iso_week | retail_445 | hijri | thai_buddhist (legacy 'iso' accepted, normalised to iso_week)",
    )
    fiscal_year_start_month: Optional[int] = Field(
        default=None,
        description="1-12, only used when calendar_type is fiscal",
    )


class HierarchySegmentLevelCreate(BaseModel):
    name: HierarchyName


class HierarchySegmentSliceCreate(BaseModel):
    name: HierarchyName
    start: int = Field(ge=1)
    length: int = Field(ge=1)


class SegmentConfigError(ValueError):
    def __init__(self, message: str, *, code: str, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.field = field


_SEGMENT_SLICES = TypeAdapter(list[HierarchySegmentSliceCreate])


def validate_segment_config(config: Any) -> dict[str, Any]:
    """Validate a supplied configuration and return a normalized copy for authoring."""
    if not isinstance(config, dict):
        raise SegmentConfigError("Segment configuration must be an object.", code="S1")
    raw_mode = config.get("mode")
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else None
    if mode not in {"delimiter", "positional"}:
        raise SegmentConfigError(
            "mode must be one of: delimiter, positional", field="mode", code="S1",
        )
    if mode == "delimiter":
        delimiter = config.get("delimiter")
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            raise SegmentConfigError(
                "Delimiter must be a single character.", field="delimiter", code="S3",
            )
        return {**config, "mode": mode}

    try:
        segments = _SEGMENT_SLICES.validate_python(config.get("segments", []))
    except ValidationError as exc:
        raise SegmentConfigError(
            "Each positional segment needs a name, a positive start and a positive length.",
            field="segments", code="S2",
        ) from exc
    if len(segments) < 2:
        raise SegmentConfigError(
            "Positional mode requires at least two segments.", field="segments", code="H2",
        )
    next_start = 1
    for segment in sorted(segments, key=lambda item: item.start):
        if segment.start < next_start:
            raise SegmentConfigError(
                "Positional segments must not overlap.", field="segments", code="S2",
            )
        next_start = segment.start + segment.length
    return {**config, "mode": mode, "segments": [segment.model_dump() for segment in segments]}


class HierarchyGenerateSegmentRequest(BaseModel):
    name: HierarchyName
    source_attribute_id: uuid.UUID
    source_attribute_source: str = Field(
        default="physical_column",
        description="physical_column | user_defined_attribute",
    )
    mode: str = Field(description="delimiter | positional")
    delimiter: Optional[str] = None
    levels: list[HierarchySegmentLevelCreate] = Field(default_factory=list)
    segments: list[HierarchySegmentSliceCreate] = Field(default_factory=list)
    description: Optional[str] = None


class HierarchyGeneratedResponse(BaseModel):
    hierarchy: HierarchyDetailResponse
    generated_attributes: list[HierarchyAttributeRef] = Field(default_factory=list)


class UnassignedDateColumn(BaseModel):
    column_id: uuid.UUID
    column_name: str
    display_name: Optional[str] = None
    data_type: str
    table_id: uuid.UUID
    table_alias: str
    is_uda: bool = False


class HierarchyBatchDateRequest(BaseModel):
    # None generates every level of a registered calendar; a grain narrows the
    # calendar to that grain's levels, and is required for an unregistered spine.
    grain: Optional[str] = None
    calendar_table_id: uuid.UUID
    # F-016-10: ``measure_ids`` was a vestige of the abandoned
    # hierarchy-measure-link design (see F-016-21); the field was validated but
    # never used to create any link. Removed — measures bind to date hierarchies
    # at query time via ``Measure.hierarchy_id`` + the join graph, not here.
    column_ids: list[uuid.UUID] = Field(default_factory=list)


class HierarchyBatchDateSkipped(BaseModel):
    column_name: str
    reason: str


class HierarchyBatchDateResponse(BaseModel):
    created_hierarchies: int
    created_aliases: int
    skipped: list[HierarchyBatchDateSkipped]


class HierarchyPreviewWarning(BaseModel):
    level_name: str
    type: str
    message: str


class HierarchyPreviewLevelSummary(BaseModel):
    ordinal: int
    name: str
    estimated_members: Optional[int] = None
    estimated_members_is_lower_bound: bool = False


class HierarchyPreviewMember(BaseModel):
    level_ordinal: int
    level_name: str
    key_value: str
    # Lossless parallel values preserve scalar identity across JSON consumers;
    # the legacy strings above/below remain compatibility/display fields.
    value: Any = None
    value_type: Optional[str] = None
    value_present: bool = False
    value_path: Optional[list[Any]] = None
    value_path_types: Optional[list[Optional[str]]] = None
    parent_value: Any = None
    parent_value_present: bool = False
    # Bug-3617 (Phase 0.5a): the member's display caption, distinct from its
    # key. Resolved from the level's display-role HierarchyLevelAttribute when
    # one is configured; defaults to ``key_value`` when none. Lets the XMLA
    # member-identity layer separate MEMBER_KEY from MEMBER_CAPTION.
    caption: Optional[str] = None
    member_ordinal: Optional[int] = None
    # Bug-3617 (Phase 0.5b): ancestor-first key path [root_key, ..., this_key]
    # for the member, when the discovery path can supply it (whole-level
    # enumeration of a single-table hierarchy). None on the drill path, where
    # the gateway reconstructs the path from the inbound canonical restriction.
    key_path: Optional[list[str]] = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    parent_key: Optional[str] = None
    children_loaded: bool = False
    child_count_estimate: Optional[int] = None


class HierarchyPreviewResponse(BaseModel):
    hierarchy_id: uuid.UUID
    hierarchy_name: str
    sample_size: int
    warnings: list[HierarchyPreviewWarning] = Field(default_factory=list)
    levels_summary: list[HierarchyPreviewLevelSummary] = Field(default_factory=list)
    members: list[HierarchyPreviewMember] = Field(default_factory=list)


