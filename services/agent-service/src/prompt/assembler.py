"""Prompt assembly for the conversational answer LLM (query planner).

System prompt (stable-first, byte-stable across turns AND day boundaries:
per-question glossary content is kept OUT of it — RG/Bug-7931 — and the daily
CURRENT_DATE is now extracted to the per-turn suffix — R1/F1 — so it changes
only when the configuration or planning rules change.
Marked cacheable at the Anthropic payload layer via ``cache_system_prefix``
(R1); the section list is also the judge's evidence source, R2):
  TASK               — planner identity, request classification, follow-up rules
  RUNTIME ROBUSTNESS — trust hierarchy, prompt injection defence
  PROJECT CONTEXT    — role, locale, brief, safety policy (date anchor removed)
  AVAILABLE MODELS   — model selection and field role rules
  GROUNDING          — term resolution rules
  OUTPUT FORMAT      — JSON schemas, validation gate, filter/limit/fallback rules

User prompt (varies per turn — kept OUT of the cacheable prefix, RG/Bug-7931):
  DATE ANCHOR          — CURRENT_DATE + relative-date rules (R1/F1: moved here
                         so the cacheable system prefix survives day boundaries)
  CATALOGUE            — framed models, field semantics, glossary or index and aliases
  CONVERSATION HISTORY — eligible recent turns
  GROUNDING MATCHES    — score>0 retrieved glossary cards (two-tier mode only)
  CURRENT QUESTION     — the question to decompose
"""
from __future__ import annotations

import copy
import html as _html
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.schemas.domains.agent_config import AgentConfigUpsert
from shared.middleware.internal_bypass import internal_request_headers
from shared.semantic.ai_disclosure import (
    row_restricted_model_ids,
    tagged_column_ids,
)
from shared.semantic.canonical_dimensions import build_canonical_dimension_list_from_snapshot
from shared.semantic.period_key_encoding import (
    ENCODINGS,
    is_known as is_known_key_encoding,
    key_type_matches,
)
from shared.schemas.measure_kinds import is_derived, is_time_variant
from shared.schemas.domains.dimensions_measures import (
    # Deliberate re-export: tests/test_agent_grounding_lane_b.py asserts the
    # additive/non-additive split via `from src.prompt.assembler import _ADDITIVE_AGGS`.
    ADDITIVE_AGGS as _ADDITIVE_AGGS,  # noqa: F401
    NON_ADDITIVE_AGGS as _NON_ADDITIVE_AGGS,  # noqa: F401
)
from shared.db.models import (
    AgentConversation,
    AgentTurn,
    KPI,
    Model,
    NamedSet,
    Project,
    ProjectAgentConfig,
    ProjectAgentModel,
    ProjectAgentModelContext,
    SourceColumnStatistics,
)
from src.guardrails.errors import safe_persisted_error_answer
from src.prompt.data import data_block
from src.derived.context import _calendar_aliases, _dimension_aliases
from src.planning.model_first import build_fingerprint_index
from src.prompt.deployed_catalogue import pin_catalogue_to_deployed
from src.retrieval.glossary import (
    AliasMapBlock,
    GlossaryCard,
    GlossaryTermIndexEntry,
    list_glossary_cards,
    retrieve_alias_maps,
    score_cards,
    term_index_from_cards,
)
from src.exec.model_surface import (
    ExecutorModelSurface,
    ExecutorSurfaceUnavailable,
    load_executor_surfaces,
    RequestedGroupUnavailable,
)
from src.exec.query import PersonaFieldScope
from src.planning.measure_metadata import MeasureRoleMetadata
from src.narrate.narrate import _CONTROL_RECORD_INSTRUCTIONS
from src.prompt.injection_directions import load_injection_directions
from src.tools.spec import make_tool_spec

from src.prompt.field_grouping import field_grouping_lines
from src.prompt.content import prompt_text

logger = logging.getLogger(__name__)

_PROMPT = json.loads(prompt_text("assembler.json"))
_DEFAULT_DEPTH = AgentConfigUpsert.model_fields["session_history_depth"].default


_TASK_PREAMBLE = prompt_text("task_preamble.txt")


_RUNTIME_ROBUSTNESS = (
    prompt_text("runtime_robustness.txt") + "\n" + load_injection_directions("planner")
)


@dataclass
class PromptBundle:
    system: str
    user: str
    narration_system: str
    allow_list_model_ids: list[UUID]
    model_profiles: list["_ModelProfile"] = field(default_factory=list)
    previous_plan: dict[str, Any] | None = None
    prior_questions: list[str] = field(default_factory=list)
    # F-023-08 — effective allowed field names per model when the
    # conversation has an active persona; None means no persona (no
    # field-level enforcement). Consumed by the execution chokepoint
    # (src.exec.query.enforce_execution_scope) so persona scoping is
    # enforced server-side, not just in the prompt text.
    persona_scopes: dict[UUID, PersonaFieldScope] | None = None
    model_personas: dict[str, str] = field(default_factory=dict)
    model_fact_groups: dict[str, str] = field(default_factory=dict)
    # R2 (F2) — the planner system prompt as an ordered list of
    # (heading, body) sections, built from the SAME parts that produce
    # ``system`` (no new content, no divergence). The judge distills its
    # evidence pack from these by keeping only the evidential headings and
    # dropping non-evidential planner boilerplate (TASK examples, OUTPUT
    # FORMAT schemas, expression rules). Rendering each section as
    # ``<heading>\n<body>`` and joining sections with a blank line reproduces
    # ``system`` byte-for-byte (see ``assemble_prompt``'s ``sys_parts`` loop).
    system_sections: list[tuple[str, str]] = field(default_factory=list)
    shape_registry: list = field(default_factory=list)
    # The same framed catalogue, aliases and cards go to planner and judge.
    grounding_matches: str = ""
    # Integration fix — the per-turn ``## DATE ANCHOR`` text (CURRENT_DATE +
    # relative-date rules) Lane G moved OUT of the cacheable system prefix into
    # the user suffix. Surfaced here so the judge can anchor its date-range
    # verification on the SAME current date the planner used; it is NOT part of
    # ``system``/``system_sections`` (which stay byte-stable across days) and
    # the judge renders it in its own per-turn user prompt, never in the
    # cacheable JUDGE_INSTRUCTIONS prefix.
    date_anchor: str = ""
    # Discovery reuses the executor-filtered profiles before the conversation
    # pin. This catalogue never expands allow_list_model_ids or field indexes.
    selectable_model_profiles: list["_ModelProfile"] = field(default_factory=list)
    # Bug-11124: a pinned query need not load unrelated catalogues. These IDs
    # are project/embed scope, not field authorization; the catalogue owner
    # binds them under the caller when describe_model topic=models requests it.
    catalogue_model_ids: list[UUID] = field(default_factory=list)
    model_catalogue_deferred: bool = False
    # Bug-10718 — the one instant this turn was anchored on, and the civil
    # date it gives each allow-listed model: ``str(profile.id)`` ->
    # ``(timezone label, date)``.
    reference_instant: datetime | None = None
    reference_dates: dict[str, tuple[str, date]] = field(default_factory=dict)
    # Narration prompts for models whose date differs from ``narration_system``.
    narration_system_by_model: dict[str, str] = field(default_factory=dict)


@dataclass
class _DimensionStats:
    distinct_count: int | None
    null_ratio: float | None
    min_value: str | None
    max_value: str | None
    values: list[str]


@dataclass
class _KpiInfo:
    id: UUID
    name: str
    display_name: str | None
    description: str | None
    certification_status: str
    expression: str | None = None
    value_measure_id: UUID | str | None = None


@dataclass
class _NamedSetInfo:
    id: UUID
    name: str
    display_name: str | None
    description: str | None
    certification_status: str
    # Deployed definition pinned by deployed_catalogue. The served-list owner
    # decides visibility; the consumer does not inspect its dependencies.
    expression: str | None = None
    builder_definition: dict | None = None
    dimensions: str | None = None


@dataclass
class _ModelProfile:
    id: UUID
    slug: str
    display_name: str
    overview: str | None
    analytical_capabilities: str | None
    abbreviation_conflict_rules: str | None
    example_questions: list[dict]
    measure_names: list[str]
    dimension_names: list[str]
    filterable_where_names: list[str]
    sortable_names: list[str]
    calendar_aliases: list[dict]
    dimension_aliases: list[dict]
    dimension_value_hints: dict[str, _DimensionStats]
    kpis: list[_KpiInfo] = field(default_factory=list)
    derived_catalogue_bound: bool = False
    # The query router's grouping of the caller's fields by fact group.
    field_grouping: dict[str, Any] | None = None
    named_sets: list[_NamedSetInfo] = field(default_factory=list)
    measure_metadata: dict[str, MeasureRoleMetadata] = field(default_factory=dict)
    dimensions: dict[str, dict[str, object]] = field(default_factory=dict)
    # R3 (Bug-7932) — per-attribute descriptions (long-form home stays the
    # glossary card; these are the ~120-char snippets rendered in the model
    # layer). Keyed by semantic name.
    measure_descriptions: dict[str, str] = field(default_factory=dict)
    dimension_descriptions: dict[str, str] = field(default_factory=dict)
    # Model hierarchies whose levels resolve to queryable dimensions:
    # [{"name", "kind", "levels": [{"name", "dimension", "time_unit"}, ...]}].
    # Rendered so the planner groups by a ready-made level instead of deriving
    # the same grain with a function. Narrowed with the dimension scope.
    hierarchies: list[dict] = field(default_factory=list)
    # Model-first substitution inputs (planning/model_first.py), all narrowed
    # with the dimension scope:
    #   dimension_definitions: {derived dimension name: stored definition SQL}
    #   dimension_fingerprints: {shared-canonicaliser fingerprint: name}
    #   physical_columns: {physical dimension name: source column name}
    dimension_definitions: dict[str, str] = field(default_factory=dict)
    dimension_fingerprints: dict[str, str] = field(default_factory=dict)
    physical_columns: dict[str, str] = field(default_factory=dict)
    measure_name_by_id: dict[str, str] = field(default_factory=dict)
    # The modeller's description of the deployed model (the hand-written
    # ``overview`` above belongs to the agent settings, not to the model).
    description: str | None = None
    context_available: bool = True
    # Bug-10270: True once the caller's surface withheld any measure or
    # dimension of this model. Free-text model context is then withheld,
    # because it is written against the full model and cannot be narrowed.
    surface_restricted: bool = False
    # The snapshot from which the field and hierarchy declarations were read.
    deployment_identity: tuple[str, int] | None = None
    alias_pairs: dict[str, str] = field(default_factory=dict)
    # The query router's authoring-disclosure decision for this caller's
    # resolved persona. A row-scoped persona can keep every logical field, so
    # an unchanged field list never proves that physical lineage may be shown.
    physical_metadata_disclosed: bool = False

    @property
    def withhold_physical_metadata(self) -> bool:
        return self.surface_restricted or not self.physical_metadata_disclosed

    @property
    def suggested_questions(self) -> list[str]:
        """Only display question text from the caller's narrowed profile."""
        return list(dict.fromkeys(
            item["q"].strip() for item in self.example_questions
            if isinstance(item, dict) and isinstance(item.get("q"), str) and item["q"].strip()
        ))


_ROW_FILTERABLE_AGGS = frozenset({"sum"})


def _row_filterable_measure_names(measure_rows: Any, visible: set[str]) -> list[str]:
    """Measures the planner may use in a row-level WHERE.

    A row filter needs a per-row value: the measure is plain (not calculated,
    not composite), is not a time variant, and sums its rows. The backing
    (source column or user-defined attribute) does not matter. A time variant
    is a completed period figure; a condition on it belongs in HAVING.
    """
    return sorted(
        m.name
        for m in measure_rows
        if not is_derived(m)
        and not is_time_variant(m)
        and (m.default_agg or "sum") in _ROW_FILTERABLE_AGGS
        and m.name in visible
    )


async def _load_dimension_value_hints(
    db: AsyncSession,
    model_id: UUID,
    columns_by_dimension: dict[str, UUID],
    max_distinct: int,
) -> dict[str, _DimensionStats]:
    """Read statistics by the physical column IDs in the deployed model."""
    if not columns_by_dimension or await row_restricted_model_ids(db, [model_id]):
        return {}
    tagged = await tagged_column_ids(db, [model_id])
    q = await db.execute(
        select(
            SourceColumnStatistics.model_column_id,
            SourceColumnStatistics.top_values,
            SourceColumnStatistics.distinct_count,
            SourceColumnStatistics.null_ratio,
            SourceColumnStatistics.min_value,
            SourceColumnStatistics.max_value,
            SourceColumnStatistics.sample_covers_table,
            SourceColumnStatistics.distinct_count_estimated,
            SourceColumnStatistics.last_error,
        )
        .where(SourceColumnStatistics.model_column_id.in_(set(columns_by_dimension.values())))
        # The latest statistics of a column win.
        .order_by(SourceColumnStatistics.computed_at, SourceColumnStatistics.id)
    )
    by_column: dict[UUID, _DimensionStats] = {}
    for (
        column_id, top_values, distinct_count, null_ratio, min_val, max_val,
        covers_table, estimated, last_error,
    ) in q.all():
        if last_error or covers_table is False or estimated:
            continue
        if column_id in tagged:
            top_values, min_val, max_val = None, None, None
        is_low_cardinality = (
            distinct_count is not None and distinct_count <= max_distinct
        )
        values: list[str] = []
        if is_low_cardinality and top_values:
            for entry in top_values[:max_distinct]:
                if isinstance(entry, dict):
                    v = entry.get("value")
                else:
                    v = entry
                if v is not None:
                    values.append(str(v))
        by_column[column_id] = _DimensionStats(
            distinct_count=distinct_count,
            null_ratio=null_ratio,
            min_value=min_val,
            max_value=max_val,
            values=values,
        )
    return {name: by_column[col] for name, col in columns_by_dimension.items() if col in by_column}


def _date_source(hierarchy: dict) -> tuple[str, str] | None:
    """The declared source date of a date-embedded hierarchy, as an attribute key."""
    config = hierarchy.get("date_config")
    if not isinstance(config, dict):
        return None
    source = config.get("source_attribute_source")
    attribute_id = config.get("source_attribute_id")
    if not source or not attribute_id:
        return None
    return str(source), str(attribute_id)


def _hierarchy_summaries(
    level_rows: Iterable[tuple],
    dimension_by_attribute: dict[tuple[str, str], str],
) -> list[dict]:
    """Group ``(hierarchy name, kind, ordinal, level name, time_unit,
    key source, key id)`` rows into planner-facing hierarchy summaries.

    A level is kept only when its key attribute is exposed as a dimension of
    the model; a hierarchy with no resolvable level is omitted so the planner
    is never pointed at a name it cannot query. Rows must already be ordered by
    hierarchy name and level ordinal.
    """
    grouped: dict[str, dict] = {}
    for row in level_rows:
        if len(row) < 7:
            continue
        (
            hierarchy_name, kind, _ordinal, level_name, time_unit, key_source, key_id,
        ) = row[:7]
        calendar_type = row[7] if len(row) > 7 else None
        fiscal_start = row[8] if len(row) > 8 else None
        hierarchy_description = row[9] if len(row) > 9 else None
        level_description = row[10] if len(row) > 10 else None
        date_source = row[11] if len(row) > 11 else None
        key_encoding = row[12] if len(row) > 12 else None
        hierarchy_type = row[13] if len(row) > 13 else None
        generator_key = row[14] if len(row) > 14 else False
        dimension = dimension_by_attribute.get((str(key_source), str(key_id)))
        if not dimension:
            continue
        entry = grouped.setdefault(
            hierarchy_name, {"name": hierarchy_name, "kind": kind, "levels": []},
        )
        if date_source and not entry.get("date_dimension"):
            date_dimension = dimension_by_attribute.get(date_source)
            if date_dimension:
                entry["date_dimension"] = date_dimension
        if calendar_type and not entry.get("calendar_type"):
            entry["calendar_type"] = calendar_type
        if fiscal_start and not entry.get("fiscal_year_start_month"):
            entry["fiscal_year_start_month"] = fiscal_start
        if hierarchy_description and not entry.get("description"):
            entry["description"] = hierarchy_description
        if hierarchy_type == "date_embedded":
            entry["generated"] = True
        level = {"name": level_name, "dimension": dimension, "time_unit": time_unit}
        if level_description:
            level["description"] = level_description
        if is_known_key_encoding(key_encoding):
            level["key_encoding"] = key_encoding
        if generator_key:
            level["generator_key"] = True
        entry["levels"].append(level)
    return [entry for entry in grouped.values() if entry["levels"]]


def _narrow_hierarchies(
    hierarchies: list[dict],
    dimension_names: set[str],
) -> list[dict]:
    """Keep only levels whose dimension is in scope; drop emptied hierarchies.

    The ``date_dimension`` pointer is kept only when that date is in scope too.
    """
    kept: list[dict] = []
    for entry in hierarchies:
        levels = [
            level for level in entry.get("levels", [])
            if level.get("dimension") in dimension_names
        ]
        if levels:
            narrowed = {**entry, "levels": levels}
            if narrowed.get("date_dimension") not in dimension_names:
                narrowed.pop("date_dimension", None)
            kept.append(narrowed)
    return kept


def _format_hierarchy_line(entry: dict) -> str:
    kind = f" ({entry['kind']})" if entry.get("kind") else ""
    calendar = entry.get("calendar_type")
    calendar_bit = f", calendar {calendar}" if calendar else ""
    fiscal = entry.get("fiscal_year_start_month")
    if fiscal:
        calendar_bit += f", fiscal start month {fiscal}"
    levels = " > ".join(
        f"{level['dimension']}"
        + (f" [{level['time_unit']}]" if level.get("time_unit") else "")
        + (f" ({level['description']})" if level.get("description") else "")
        for level in entry.get("levels", [])
    )
    description = entry.get("description")
    desc_bit = f" — {description}" if description else ""
    return f"  - {entry['name']}{kind}{calendar_bit}: {levels}{desc_bit}"


async def _deployed_semantics(db: AsyncSession, model: Model):
    """Dimension, hierarchy-level and measure rows of the DEPLOYED version, in the
    shapes the profile builder reads; ``None`` (and a warning) when the snapshot
    cannot be read. Uses the shared deployed-snapshot loader, never live rows."""
    from types import SimpleNamespace

    from shared.deploy_resolver_core import load_deployed_snapshot
    from src.prompt.deployed_catalogue import CatalogueSnapshotInvalidError

    try:
        snapshot = await load_deployed_snapshot(
            db, model, family="model fields", error_cls=CatalogueSnapshotInvalidError,
        )
    except CatalogueSnapshotInvalidError as exc:
        logger.warning("model %s left out of the agent catalogue: %s", model.id, exc)
        return None
    if snapshot is None:
        return None

    def valid(family: str) -> list[dict]:
        return [r for r in snapshot.get(family) or [] if isinstance(r, dict) and not r.get("is_invalid")]

    columns = {str(r.get("id")): r for r in snapshot.get("columns") or [] if isinstance(r, dict)}
    udas = {str(r.get("id")): r for r in snapshot.get("user_defined_attributes") or [] if isinstance(r, dict)}
    dim_rows = []
    for d in valid("dimensions"):
        column = columns.get(str(d.get("source_column_id"))) or {}
        uda = udas.get(str(d.get("user_defined_attribute_id"))) or {}
        dim_rows.append((
            d.get("name"), d.get("is_time_dim"), d.get("time_grain"),
            # A field built on a user-defined attribute with no description of
            # its own is described by that attribute.
            d.get("description") or uda.get("description"),
            d.get("source_column_id"), d.get("user_defined_attribute_id"), d.get("calc_expression"),
            column.get("column_name"), uda.get("expression"), column.get("data_type"),
            uda.get("output_data_type"),
        ))

    def _generator_key(level: dict) -> bool:
        if level.get("key_attribute_source") != "user_defined_attribute":
            return False
        return bool(udas.get(str(level.get("key_attribute_id")), {}).get("is_generated"))

    hierarchy_rows = sorted(
        (
            (h.get("name"), h.get("dimension_kind"), lvl.get("ordinal"), lvl.get("name"),
             lvl.get("time_unit"), lvl.get("key_attribute_source"), lvl.get("key_attribute_id"),
             h.get("calendar_type"), h.get("fiscal_year_start_month"), h.get("description"),
             lvl.get("description"), _date_source(h), lvl.get("key_encoding"), h.get("type"),
             _generator_key(lvl))
            for h in snapshot.get("hierarchies") or [] if isinstance(h, dict)
            for lvl in h.get("levels") or [] if isinstance(lvl, dict)
        ),
        key=lambda row: (str(row[0] or ""), row[2] if isinstance(row[2], int) else 0),
    )
    measure_fields = (
        "id", "name", "description", "measure_type", "user_defined_attribute_id", "expression",
        "data_type", "default_agg", "format", "calc_agg_mode", "variant_kind",
        "variant_of_measure_id", "variant_n", "is_additive", "semi_additive_behavior",
        "calendar_model_table_id", "hierarchy_id", "date_dimension_column_id",
        "date_dimension_uda_id",
        "resolved_calendar_id", "resolved_date_col_id", "cross_model_source_model_id",
        "cross_model_source_measure_id",
    )
    measure_rows = [SimpleNamespace(**{f: r.get(f) for f in measure_fields}) for r in valid("measures")]
    for m in measure_rows:
        m.description = m.description or (
            udas.get(str(m.user_defined_attribute_id)) or {}
        ).get("description")
    return dim_rows, hierarchy_rows, measure_rows, snapshot


def _model_description(snapshot: dict) -> str | None:
    """The deployed model's own description, or ``None`` when it has none."""
    model = snapshot.get("model") if isinstance(snapshot, dict) else None
    text = model.get("description") if isinstance(model, dict) else None
    return text.strip() or None if isinstance(text, str) else None


async def _load_model_profiles(
    db: AsyncSession,
    project_id: UUID,
    allow_list_ids: Iterable[UUID],
) -> list[_ModelProfile]:
    ids = list(allow_list_ids)
    if not ids:
        return []
    models_q = await db.execute(select(Model).where(Model.id.in_(ids)))
    models = {m.id: m for m in models_q.scalars().all()}

    ctx_q = await db.execute(
        select(ProjectAgentModelContext).where(
            ProjectAgentModelContext.project_id == project_id,
            ProjectAgentModelContext.model_id.in_(ids),
        )
    )
    ctx_by_model = {c.model_id: c for c in ctx_q.scalars().all()}

    profiles: list[_ModelProfile] = []
    for mid in ids:
        m = models.get(mid)
        if m is None:
            continue
        # Bug-10098: an undeployed model cannot serve. Keep it out of the
        # catalogue so the planner cannot pick it, and so grounding does not
        # spend a query-router tenant slot on a 409.
        if getattr(m, "deployed_version_id", None) is None:
            logger.warning(
                "Bug-10098: model %s (%s) is allow-listed but has no deployed "
                "version; omitting it from the agent catalogue.",
                mid, getattr(m, "slug", None),
            )
            continue
        c = ctx_by_model.get(mid)
        # T20-DEEP-AUDIT F10: field semantics (definitions, aggregation, types,
        # hierarchies) come from the deployed snapshot the executor serves, never
        # from the draft. An unreadable snapshot leaves the model out.
        version_id = m.deployed_version_id
        epoch = getattr(m, "deploy_epoch", None)
        deployed = await _deployed_semantics(db, m)
        if deployed is None:
            continue
        dim_rows, hierarchy_rows, measure_rows, deployed_snapshot = deployed
        # A deployed snapshot supplies the aliases even before the first
        # refresh. Only the refresh and authoring paths may persist context.
        has_context = bool(deployed_snapshot) or (c is not None and c.derived_at is not None)
        if not has_context:
            logger.warning(
                "%s for project_id=%s model_id=%s and no deployed context",
                "No ProjectAgentModelContext" if c is None else "Context has never been derived",
                project_id, mid,
            )
        # Bug-10392: names are also deployed definitions. Live catalogue rows
        # may contain draft-only fields or draft renames before publication.
        measures = sorted(m.name for m in measure_rows if m.name)
        dimensions = sorted(row[0] for row in dim_rows if row[0])
        dimension_metadata: dict[str, dict[str, object]] = {}
        dimension_descriptions: dict[str, str] = {}
        # Hierarchy levels reference their key attribute by (source, id);
        # this map resolves a level to the dimension name the planner may use.
        dimension_by_attribute: dict[tuple[str, str], str] = {}
        # Model-first substitution inputs: the stored definition of every
        # derived dimension and the physical column behind every plain one.
        dimension_definitions: dict[str, str] = {}
        physical_columns: dict[str, str] = {}
        columns_by_dimension: dict[str, UUID] = {}
        for (
            name, is_time_dim, time_grain, description, column_id, uda_id,
            calc_expression, column_name, uda_expression, column_type, uda_type,
        ) in dim_rows:
            dimension_metadata[name] = {
                "kind": "time" if is_time_dim else None,
                "is_time_dim": bool(is_time_dim),
                "time_grain": time_grain,
                # Output type of the dimension value (UDA output type for a
                # derived dimension, column type otherwise). Field-role
                # inference uses it to tell an integer calendar part (month
                # number, cyclic) from a date-typed period key (stable).
                "data_type": (uda_type if uda_id is not None else column_type) or None,
            }
            if description and description.strip():
                dimension_descriptions[name] = description.strip()
            if column_id is not None:
                dimension_by_attribute[("physical_column", str(column_id))] = name
            if uda_id is not None:
                dimension_by_attribute[("user_defined_attribute", str(uda_id))] = name
            definition = uda_expression if uda_id is not None else calc_expression
            if definition and definition.strip():
                dimension_definitions[name] = definition.strip()
            elif column_name:
                physical_columns[name] = column_name
                if uda_id is None and not calc_expression:
                    try:
                        columns_by_dimension[name] = UUID(str(column_id))
                    except ValueError:
                        # A snapshot without a physical ID cannot supply values.
                        pass

        hierarchies = _hierarchy_summaries(hierarchy_rows, dimension_by_attribute)

        # The shared owner merges standalone and hierarchy identities. Keep
        # the existing catalogue names, but carry its temporal declaration to
        # every published name of the same backing attribute (Bug-11121).
        canonical_dimensions = build_canonical_dimension_list_from_snapshot(
            [d for d in deployed_snapshot.get("dimensions") or []
             if isinstance(d, dict) and not d.get("is_invalid")],
            [h for h in deployed_snapshot.get("hierarchies") or [] if isinstance(h, dict)],
        )
        canonical_by_name = {
            name: dimension for dimension in canonical_dimensions for name in dimension.all_names
        }
        time_declarations: dict[str, set[tuple[object, object]]] = {}
        for row in hierarchy_rows:
            hierarchy_name, kind, _ordinal, level_name, unit = row[:5]
            canonical = canonical_by_name.get(f"{hierarchy_name}.{level_name}")
            if kind == "time" and canonical is not None:
                encoding = row[12] if len(row) > 12 else None
                time_declarations.setdefault(canonical.backing_key, set()).add((unit, encoding))
        for name, meta in dimension_metadata.items():
            canonical = canonical_by_name.get(name)
            if canonical is None or not canonical.is_time_dim:
                continue
            meta.update(kind="time", is_time_dim=True)
            declarations = time_declarations.get(canonical.backing_key, set())
            if not declarations:
                continue
            units = {unit for unit, _encoding in declarations}
            # An absent encoding is partial metadata, not a disagreement
            # with another hierarchy's explicit encoding of the same key.
            encodings = {encoding for _unit, encoding in declarations if encoding is not None}
            if len(units) != 1 or len(encodings) > 1:
                meta["time_metadata_conflict"] = True
                continue
            unit = next(iter(units))
            encoding = next(iter(encodings), None)
            if any(
                dimension_metadata.get(alias, {}).get("time_grain") not in (None, unit)
                for alias in canonical.all_names
            ) or (
                encoding is not None and (
                    not is_known_key_encoding(encoding)
                    or ENCODINGS[encoding].unit != unit
                    or not key_type_matches(encoding, meta["data_type"])
                )
            ):
                meta["time_metadata_conflict"] = True
                continue
            meta["time_grain"] = unit
            if encoding is not None:
                meta["key_encoding"] = encoding

        # R3 review R1 finding 1 — resolve variant lineage to the base measure
        # NAME (the prompt lists names, never UUIDs). Same-model lookup from
        # the rows already loaded; no extra query.
        measure_name_by_id = {m.id: m.name for m in measure_rows}
        measure_metadata = {
            m.name: MeasureRoleMetadata.from_mapping(
                m.name,
                {
                    "measure_type": m.measure_type,
                    "source_kind": "user_defined_attribute"
                    if m.user_defined_attribute_id is not None
                    else "calculated_expression"
                    if m.expression
                    else "physical_column",
                    "data_type": m.data_type,
                    "default_agg": m.default_agg,
                    "format": m.format,
                    "expression": m.expression,
                    "calc_agg_mode": m.calc_agg_mode,
                    "variant_kind": m.variant_kind,
                    "variant_of_measure": measure_name_by_id.get(
                        m.variant_of_measure_id
                    )
                    if m.variant_of_measure_id
                    else None,
                    "variant_of_measure_id": str(m.variant_of_measure_id)
                    if m.variant_of_measure_id
                    else None,
                    "variant_n": m.variant_n,
                    "is_additive": m.is_additive,
                    "semi_additive_behavior": getattr(
                        m, "semi_additive_behavior", None
                    ),
                    "calendar_model_table_id": str(m.calendar_model_table_id)
                    if m.calendar_model_table_id
                    else None,
                    "hierarchy_id": str(m.hierarchy_id) if m.hierarchy_id else None,
                    "date_dimension_column_id": str(m.date_dimension_column_id)
                    if m.date_dimension_column_id
                    else None,
                    "date_dimension_uda_id": str(m.date_dimension_uda_id)
                    if m.date_dimension_uda_id
                    else None,
                    "resolved_calendar_id": str(m.resolved_calendar_id)
                    if m.resolved_calendar_id
                    else None,
                    "resolved_date_col_id": str(m.resolved_date_col_id)
                    if m.resolved_date_col_id
                    else None,
                    "cross_model_source_model_id": str(m.cross_model_source_model_id)
                    if m.cross_model_source_model_id
                    else None,
                    "cross_model_source_measure_id": str(m.cross_model_source_measure_id)
                    if m.cross_model_source_measure_id
                    else None,
                },
            )
            for m in measure_rows
        }
        measure_descriptions = {
            m.name: m.description.strip()
            for m in measure_rows
            if m.description and m.description.strip()
        }
        # Lane 4: a cross-model reference measure is answered by the query
        # router like a composite measure, so it is an ordinary executable
        # measure here too.
        visible_measures = set(measures)
        executable_measures = list(measures)
        filterable_measures = _row_filterable_measure_names(
            measure_rows, visible_measures,
        )
        filterable_where = sorted(set(dimensions) | set(filterable_measures))
        sortable = sorted(set(dimensions) | visible_measures)

        dim_hints = await _load_dimension_value_hints(
            db, mid, columns_by_dimension, max_distinct=m.glossary_max_distinct,
        )

        kpi_q = await db.execute(
            select(
                KPI.id,
                KPI.name,
                KPI.display_name,
                KPI.description,
                KPI.certification_status,
                KPI.expression,
                KPI.value_measure_id,
            )
            .where(KPI.model_id == mid, KPI.certification_status != "deprecated")
            # Deterministic order (cache-prefix byte-stability): unordered reads
            # would reshuffle the KPI list between calls.
            .order_by(KPI.name, KPI.id)
        )
        kpi_infos = [
            _KpiInfo(
                id=row[0],
                name=row[1],
                display_name=row[2],
                description=row[3],
                certification_status=row[4],
                expression=row[5],
                value_measure_id=row[6],
            )
            for row in kpi_q.all()
        ]
        # Bug-8712: the agent is a consumption surface, so the catalogue it
        # offers the LLM is the DEPLOYED one. A draft rename or an undeployed
        # KPI reaching this list is the same leak the BI catalogues closed under
        # F-017-05, on a transport nobody enumerated.
        kpi_infos = await pin_catalogue_to_deployed(
            db, m, family="kpis", rows=kpi_infos,
        )

        ns_q = await db.execute(
            select(NamedSet.id, NamedSet.name, NamedSet.display_name, NamedSet.description, NamedSet.certification_status)
            .where(NamedSet.model_id == mid)
            # Deterministic order (cache-prefix byte-stability): unordered reads
            # would reshuffle the named-set list between calls.
            .order_by(NamedSet.name, NamedSet.id)
        )
        ns_infos = [
            _NamedSetInfo(id=row[0], name=row[1], display_name=row[2], description=row[3], certification_status=row[4])
            for row in ns_q.all()
        ]
        # Bug-8712: same authority, and here it also keeps the prompt honest —
        # `preview_named_set` now serves the deployed definition and withholds a
        # set the deployed version does not contain, so advertising an
        # unpublished set would guarantee a failed tool call.
        ns_infos = await pin_catalogue_to_deployed(
            db, m, family="named_sets", rows=ns_infos,
        )

        profiles.append(
            _ModelProfile(
                id=m.id,
                slug=m.slug,
                display_name=m.display_name,
                overview=getattr(c, "model_overview", None),
                description=_model_description(deployed_snapshot),
                analytical_capabilities=getattr(c, "analytical_capabilities", None),
                abbreviation_conflict_rules=getattr(
                    c, "abbreviation_conflict_rules", None
                ),
                example_questions=list(getattr(c, "example_questions", []) or []),
                measure_names=executable_measures,
                dimension_names=dimensions,
                dimensions=dimension_metadata,
                filterable_where_names=filterable_where,
                sortable_names=sortable,
                measure_metadata=measure_metadata,
                measure_descriptions=measure_descriptions,
                dimension_descriptions=dimension_descriptions,
                hierarchies=hierarchies,
                dimension_definitions=dimension_definitions,
                dimension_fingerprints=build_fingerprint_index(dimension_definitions),
                physical_columns=physical_columns,
                measure_name_by_id={str(mid): name for mid, name in measure_name_by_id.items()},
                alias_pairs=(deployed_snapshot.get("model_alias_map") or {}).get("alias_map") or {},
                calendar_aliases=_calendar_aliases(deployed_snapshot),
                dimension_aliases=_dimension_aliases(deployed_snapshot),
                dimension_value_hints=dim_hints,
                kpis=kpi_infos,
                named_sets=ns_infos,
                context_available=has_context,
                deployment_identity=(str(version_id), epoch) if version_id and epoch is not None else None,
            )
        )
    # Cache-prefix byte-stability: AVAILABLE MODELS renders profiles in list
    # order (_format_model_layer), so the order must be deterministic across
    # calls regardless of DB row order. This is the single authoritative
    # ordering point; allow_ids and persona/pin derivations inherit it.
    return _sorted_model_profiles(profiles)


def _sorted_model_profiles(profiles: list[_ModelProfile]) -> list[_ModelProfile]:
    """Deterministic model order for the AVAILABLE MODELS section.

    Sort by (display_name, slug, id): display_name/slug give a human-stable
    order, id is the final tiebreak when two models share a name. Extracted as a
    pure helper so the ordering contract (cache-prefix byte-stability) is unit
    testable with scrambled input, independent of the DB load path.
    """
    return sorted(
        profiles,
        key=lambda p: (
            (p.display_name or "").casefold(),
            (p.slug or "").casefold(),
            str(p.id),
        ),
    )


HISTORY_WITHHELD_ANSWER = "Earlier answer withheld from AI history."

# semantic_query tools whose answers carry no result values.
_VALUE_FREE_TOOLS = frozenset({"describe_model"})


def eligible_history(turns: list[AgentTurn]) -> list[AgentTurn]:
    """Exclude refused and unreleased turns before retrieval or replay."""
    return [turn for turn in turns if getattr(turn, "status", None) not in {
        "refused", "judge_blocked", "judge_pending", "streaming",
    }]


async def withheld_history_turn_ids(db: AsyncSession, turns: list[AgentTurn]) -> set[UUID]:
    """Earlier turns whose answer text must not be sent to an AI provider now.

    A historic tag verdict cannot prove that current persona, CLS and RLS still
    authorize the old result. Until the query owner supplies that proof, keep
    result-bearing answers only in the stored human history. Query records are
    retained for optimisation; value-free descriptions and clarifications can
    still supply conversational context.
    """
    withheld: set[UUID] = set()
    for turn in turns:
        if not getattr(turn, "answer_text", None):
            continue
        diagnostics = (getattr(turn, "llm_plan", None) or {}).get("diagnostics") or {}
        if diagnostics.get("ai_disclosure") == "result_values_withheld":
            withheld.add(turn.id)
            continue
        if getattr(turn, "status", None) == "error":
            continue  # Every prompt renderer uses the public error catalogue.
        semantic_query = getattr(turn, "semantic_query", None)
        if isinstance(semantic_query, dict) and semantic_query.get("tool") in _VALUE_FREE_TOOLS:
            continue
        plan = getattr(turn, "llm_plan", None)
        # persist_turn records zero rows even when a clarification ran no query.
        if (getattr(turn, "status", None) == "clarify"
                and isinstance(plan, dict) and plan.get("clarify")
                and semantic_query is None and not getattr(turn, "routed_sql", None)
                and getattr(turn, "query_result_rows", None) in (None, 0)
                and getattr(turn, "query_result_sample", None) is None):
            continue
        # Missing provenance is not proof that a legacy answer was value-free.
        withheld.add(turn.id)
    return withheld


async def _conversation_history(
    db: AsyncSession,
    conversation: AgentConversation,
    max_turns: int | None = None,
    exclude_turn_id: UUID | None = None,
) -> list[AgentTurn]:
    """Return the last *max_turns* turns of a conversation.

    The caller passes the conversation it holds; its AI history floor is read
    from that object. The evaluation runner's conversation is never stored, so
    it has no turns and the history is empty.

    F-023-22 — the caller passes ``session_history_depth`` so an admin who
    raises the depth above the old hard-coded 30 actually loads that many
    turns (the cap previously clipped silently at 30).

    F-023-16 — ``exclude_turn_id`` drops the just-persisted turn when the
    judge rebuilds the prompt, so the agent's own CONVERSATION HISTORY does
    not contain the current question/answer (which ``_prior_turns_for_judge``
    already excludes — the two evidence views must agree)."""
    q = await db.execute(
        select(AgentTurn)
        .where(
            AgentTurn.conversation_id == conversation.id,
            AgentTurn.turn_index >= (conversation.ai_history_start_turn_index or 0),
        )
        .order_by(AgentTurn.turn_index)
    )
    turns = list(q.scalars().all())
    if exclude_turn_id is not None:
        turns = [t for t in turns if t.id != exclude_turn_id]
    if max_turns is None:
        max_turns = system_snapshot_get("agent.history_window_turns")
    if max_turns > 0:
        turns = turns[-max_turns:]
    return turns


def _truncation_boundary(turns: list[AgentTurn], depth: int) -> int:
    """Return the index into *turns* where full content starts.

    Turns before this index are rendered as user-question-only.
    """
    if depth <= 0 or len(turns) <= depth:
        return 0
    return len(turns) - depth


def _format_date_context(
    today: date | None = None,
    timezone_name: str | None = None,
    reference_instant: datetime | None = None,
) -> str:
    d = today or date.today()
    yesterday = d - timedelta(days=1)
    first_of_month = d.replace(day=1)
    last_month_end = first_of_month - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    first_of_year = d.replace(month=1, day=1)
    last_year_start = date(d.year - 1, 1, 1)
    last_year_end = date(d.year - 1, 12, 31)
    december_year = d.year if d.month == 12 else d.year - 1

    instant_line = (
        f"REFERENCE_INSTANT = {reference_instant.isoformat()}\n"
        if reference_instant is not None else ""
    )
    return (
        instant_line
        + f"CURRENT_DATE = {d.isoformat()}\n"
        + (f"TIMEZONE = {timezone_name}\n" if timezone_name else "")
        + _PROMPT["date_rules"].format(
            d=d.isoformat(),
            yesterday=yesterday.isoformat(),
            first_of_month=first_of_month.isoformat(),
            last_month_start=last_month_start.isoformat(),
            last_month_end=last_month_end.isoformat(),
            year=d.year,
            first_of_year=first_of_year.isoformat(),
            last_year_start=last_year_start.isoformat(),
            last_year_end=last_year_end.isoformat(),
            previous_year=d.year - 1,
            december_year=december_year,
        )
    )


def _format_project_layer(
    cfg: ProjectAgentConfig,
    today: date | None = None,
    include_date: bool = True,
    project_name: str | None = None,
) -> str:
    """Planner PROJECT CONTEXT block.

    R1 (F1): ``include_date=False`` omits the CURRENT_DATE / relative-date
    section so this block is byte-stable across day boundaries when it forms
    the cacheable system prefix. ``assemble_prompt`` sets it False and moves
    the date anchor into the per-turn user prompt (``_format_date_anchor``).
    The default stays True so the narration layer and any direct caller (and
    the existing framing tests) keep the embedded date context unchanged.
    """
    role = (cfg.agent_role or _PROMPT["default_role"]).strip()
    safety = (cfg.safety_policy or "").strip()
    locale = (cfg.default_locale or _PROMPT["default_locale"]).strip()
    brief = (cfg.project_brief or "").strip()

    parts = []
    if project_name:
        parts.append(f"Project: {project_name}.")
    parts += [
        f"Your domain expertise: {role}.",
        f"Default locale: {locale}.",
    ]
    if include_date:
        parts += ["", _format_date_context(today)]
    parts += [
        "",
        "PROJECT BRIEF:",
        brief or "(no brief provided)",
    ]
    # Bug-10635: the modeller's guidance on how to write queries. It reaches
    # this planner block only (content rules and brand guidelines reach the
    # narration only). Safety, below, still overrides it.
    guidance = getattr(cfg, "planner_guidance", None)
    guidance = guidance.strip() if isinstance(guidance, str) else ""
    if guidance:
        parts += [
            "",
            _PROMPT["guidance"],
            guidance,
        ]
    if safety:
        parts += [
            "",
            "SAFETY POLICY:",
            _PROMPT["safety_precedence"],
            _PROMPT["denied_topics"],
            safety,
        ]

    return "\n".join(parts)


async def _model_local_today(
    db, project_id, model_id, instant: datetime | None = None,
) -> tuple[str, date]:
    """The civil date of ``instant`` (default now) in the model's timezone.

    Resolution is the existing locale setting: model, then project, then the
    registry default GMT. A resolver failure or an unknown zone falls back to
    GMT and the returned label says so, so the date is never presented as the
    configured zone's date.
    """
    from zoneinfo import ZoneInfo

    instant = instant or datetime.now(timezone.utc)
    tz_name = "GMT"
    try:
        from shared.config.resolver import get_setting

        model_uuid = model_id if isinstance(model_id, UUID) else None
        if isinstance(model_id, str):
            try:
                model_uuid = UUID(model_id)
            except ValueError:
                model_uuid = None
        resolved = await get_setting(
            "locale.timezone",
            tenant_session=db,
            project_id=project_id,
            model_id=model_uuid,
        )
        if isinstance(resolved, str) and resolved.strip():
            tz_name = resolved.strip()
    except Exception:
        logger.warning("period window: locale.timezone could not be resolved; using GMT")
        return "GMT (the time zone setting could not be read)", instant.astimezone(
            ZoneInfo("UTC")
        ).date()
    try:
        zone = ZoneInfo("UTC" if tz_name == "GMT" else tz_name)
    except Exception:
        logger.warning("period window: unknown time zone %r; using GMT", tz_name)
        return (
            f"GMT (the configured time zone {tz_name!r} is not recognised)",
            instant.astimezone(ZoneInfo("UTC")).date(),
        )
    return tz_name, instant.astimezone(zone).date()


def model_reference(bundle: Any, model_id: Any) -> tuple[str | None, tuple[str, date] | None]:
    """The bundle key and ``(timezone label, date)`` for the model a plan used."""
    from src.planning.model_first import profile_for_model

    profile = profile_for_model(bundle, model_id)
    if profile is None:
        return None, None
    key = str(profile.id)
    return key, (getattr(bundle, "reference_dates", None) or {}).get(key)


def model_narration_system(bundle: Any, model_id: Any) -> str:
    """The narration prompt carrying the date of the model a plan used."""
    key, _ = model_reference(bundle, model_id)
    by_model = getattr(bundle, "narration_system_by_model", None) or {}
    return by_model.get(key) or getattr(bundle, "narration_system", "")


def _format_reference_anchor(
    groups: list[tuple[tuple[str, date], list[str]]],
    reference_instant: datetime | None = None,
) -> str:
    """The DATE ANCHOR for one or more (timezone, date) groups of models.

    One group renders exactly the single-date block. Several render one block
    per group, naming its models, so the planner counts each model's relative
    dates from that model's own date.
    """
    if len(groups) == 1:
        (tz_name, today), _ = groups[0]
        return _format_date_anchor(today, tz_name, reference_instant)
    parts = [
        _PROMPT["time_zones"]
    ]
    for (tz_name, today), names in groups:
        parts += [
            "", f"### Models:\n{data_block(names)}",
            _format_date_anchor(today, tz_name, reference_instant),
        ]
    return "\n".join(parts)


def _format_date_anchor(
    today: date | None = None,
    timezone_name: str | None = None,
    reference_instant: datetime | None = None,
) -> str:
    """R1 (F1) — the per-turn DATE ANCHOR block for the planner user prompt.

    CURRENT_DATE and relative-date rules are the one volatile part of the old
    PROJECT CONTEXT; moving them here keeps the cacheable system prefix
    byte-stable across day boundaries (the cache survives a new day). The text
    is identical to what ``_format_project_layer`` used to embed, so the planner
    reads exactly the same date guidance — only its location changed.
    """
    return _format_date_context(today, timezone_name, reference_instant)


def _format_narration_project_layer(
    cfg: ProjectAgentConfig,
    today: date | None = None,
    timezone_name: str | None = None,
    reference_instant: datetime | None = None,
) -> str:
    """Project context for the narration LLM — includes brand and content rules
    that are intentionally excluded from the query-planner system prompt."""
    role = (cfg.agent_role or _PROMPT["default_role"]).strip()
    safety = (cfg.safety_policy or "").strip()
    locale = (cfg.default_locale or _PROMPT["default_locale"]).strip()
    brief = (cfg.project_brief or "").strip()
    brand = (cfg.brand_guidelines or "").strip()
    content = (cfg.content_rules or "").strip()

    parts = [
        f"Your domain expertise: {role}.",
        f"Default locale: {locale}.",
        "",
        _format_date_context(today, timezone_name, reference_instant),
        "",
        "PROJECT BRIEF:",
        brief or "(no brief provided)",
    ]
    if safety:
        parts += [
            "",
            "SAFETY POLICY:",
            _PROMPT["narrator_safety"],
            safety,
        ]
    if brand:
        parts += ["", "BRAND GUIDELINES:", brand]
    if content:
        parts += ["", "CONTENT RULES:", content]
    return "\n".join(parts)


def _build_narration_system(
    cfg: ProjectAgentConfig,
    today: date | None = None,
    timezone_name: str | None = None,
    reference_instant: datetime | None = None,
) -> str:
    role = (cfg.agent_role or _PROMPT["default_role"]).strip()
    narration_context = _format_narration_project_layer(
        cfg, today, timezone_name, reference_instant,
    )
    return (
        _PROMPT["narrator_role"].format(
            role=role,
        )
        + _CONTROL_RECORD_INSTRUCTIONS
        + _PROMPT["narrator_currency"]
        + narration_context
        + "\n\n"
        + load_injection_directions("narrator")
    )


# R3 (Bug-7932) — per-attribute semantics rendering.
# Additivity classification. Bug-8257 moved this to the shared producer domain
# (``shared/schemas/domains/dimensions_measures``) alongside the coercion that
# now makes ``Measure.is_additive`` trustworthy, so the prompt catalogue and the
# persisted flag cannot disagree; the local names are aliases of the shared
# frozensets. Derived from ``VALID_DEFAULT_AGGS`` so a newly added aggregation
# cannot silently escape classification: only sum and count are additive (they
# re-sum across disjoint partitions); everything else in the domain —
# avg/min/max/count_distinct and the quantile stat types — is non-additive by
# construction. A contract test pins the derivation against the producer domain.


def _coerce_prompt_text(value: object) -> str:
    """Bug-7953 — normalise an untyped-JSONB field to prompt-safe text.

    ``example_questions`` entries are stored as untyped JSONB and the
    ``decomposition`` field legitimately arrives as either a display string or
    a structured dict (the eval harness's ``expected_decomposition`` shape).
    Strings are stripped; dicts/lists render as compact deterministic JSON
    (sorted keys, so the cacheable prefix stays byte-stable); None/empty
    become ""; any other scalar goes through ``str()``. Never raises.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, sort_keys=True, separators=(", ", ": "))
        except (TypeError, ValueError):
            return str(value)
    return str(value).strip()


def _truncate_description(text: str | None) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    if not text:
        return None
    cap = system_snapshot_get("agent.attribute_description_chars")
    if len(text) <= cap:
        return text
    return text[: cap - 1].rstrip() + "…"


def _format_descriptive_metadata_block(label: str, text: str) -> list[str]:
    """Render lower-trust catalogue prose as a delimited data block.

    Bug-10834 / S6 H-A: overview and similar descriptive fields are consumed by
    the planner but must never be treated as instructions. Keeping the raw text
    preserves consumption proof; delimiters + labelling implement the adopted
    ignore-and-plan policy without stripping the string from the prompt.
    """
    body = text.strip()
    if not body:
        return []
    return [
        _PROMPT["metadata"].format(
            label=label,
        ),
        "<<<DESCRIPTIVE_METADATA",
        body,
        "DESCRIPTIVE_METADATA>>>",
    ]


def _measure_semantics_line(
    name: str,
    md: MeasureRoleMetadata | None,
    description: str | None,
) -> str:
    """One compact catalogue line for a measure: name (agg, type, additivity,
    variant) — description. Only facts the metadata actually carries are
    emitted, so the line never asserts additivity/variant the model did not
    declare."""
    facts: list[str] = []
    if md is not None:
        if md.default_agg:
            facts.append(md.default_agg)
        if md.data_type:
            facts.append(md.data_type)
        additive = md.effective_is_additive()
        if additive is True:
            facts.append("additive")
        elif additive is False:
            facts.append("non-additive across periods" if md.variant_kind else "non-additive")
        if md.variant_kind:
            variant = f"variant: {md.canonical_variant_kind or md.variant_kind}"
            # Lineage renders only when the base measure resolved to a NAME
            # (an invalid or deleted base leaves it None); the prompt lists
            # names only.
            if md.variant_of_measure:
                variant += f" of {md.variant_of_measure}"
            facts.append(variant)
    suffix = f" — {description}" if description else ""
    fact_str = f" ({', '.join(facts)})" if facts else ""
    return f"  - {name}{fact_str}{suffix}"


def _dimension_semantics_line(
    name: str,
    meta: dict[str, object] | None,
    description: str | None,
    definition: str | None = None,
) -> str:
    """One compact catalogue line for a dimension: name (date grain) =
    definition — description. Only the temporal fact is emitted (dimensions
    do not carry a reliable type family on the Dimension row); the
    definition shows what a derived dimension already computes, so the
    planner picks it instead of deriving the same thing; the description
    carries the business meaning."""
    facts: list[str] = []
    if isinstance(meta, dict) and meta.get("is_time_dim"):
        grain = meta.get("time_grain")
        facts.append(f"date, {grain} grain" if grain else "date")
    if isinstance(meta, dict) and meta.get("data_type"):
        facts.append(f"type {meta.get('data_type')}")
    suffix = f" — {description}" if description else ""
    fact_str = f" ({', '.join(facts)})" if facts else ""
    definition_str = (
        f" = {_truncate_description(definition.replace(chr(34), ''))}"
        if definition else ""
    )
    return f"  - {name}{fact_str}{definition_str}{suffix}"


def _format_model_catalogue_layer(
    profiles: list[_ModelProfile] | list[SelectableModelInfo], selected_model_id: UUID | None,
    *, deferred: bool = False,
) -> str:
    if deferred:
        return (
            _PROMPT["selected_model"]
        )
    lines = [
        _PROMPT["selectable_models"],
    ]
    for p in profiles:
        selected = " [current model]" if p.id == selected_model_id else ""
        lines.append(f"- {p.display_name} (id: {p.id}, slug: {p.slug}){selected}")
        overview = _truncate_description(p.overview)
        if overview:
            for line in _format_descriptive_metadata_block("Purpose", overview):
                lines.append(f"  {line}")
    return "\n".join(lines)


def _model_rules() -> str:
    sections: list[str] = [
        _PROMPT["models"],
    ]
    sections.append(
        _PROMPT["model_selection"]
    )
    sections.append(
        _PROMPT["field_roles"]
    )
    return "\n\n".join(sections)


def _field_list(names: list[str], profile: _ModelProfile) -> str:
    """Names of one role list, without repeating a full list printed above it."""
    rest, parts = list(names), []
    for label, listed in (
        ("every measure above", profile.measure_names),
        ("every dimension above", profile.dimension_names),
    ):
        if len(listed) > 1 and set(listed) <= set(names):
            parts.append(label)
            rest = [name for name in rest if name not in set(listed)]
    return ", ".join(parts + rest) or "(none)"


def _format_model_layer(
    profiles: list[_ModelProfile],
    primary_model_id: UUID | None = None,
    *, include_rules: bool = True,
) -> str:
    if not profiles:
        return "(no models allow-listed)"
    sections = [_model_rules()] if include_rules else []
    if primary_model_id is not None:
        primary = next((p for p in profiles if p.id == primary_model_id), None)
        if primary is not None:
            sections.append(
                f"\nPrimary model: {primary.display_name} (slug: {primary.slug})"
            )
    sections.append("")
    for p in profiles:
        # Bug-5398 — expose time/date dimensions so the planner knows
        # which dimensions support grain shorthand bucketing.
        time_dims = [
            name for name in p.dimension_names
            if name in p.dimensions
            and (
                (isinstance(p.dimensions[name], dict) and p.dimensions[name].get("is_time_dim"))
                or (hasattr(p.dimensions[name], "is_time_dim") and p.dimensions[name].is_time_dim)
            )
        ]
        lines = [
            f"### Model: {p.display_name} (id: {p.id}, slug: {p.slug})",
        ]
        # Bug-7934 — disclose missing operational context so the planner
        # does not make claims about calendar tables or dimension aliases
        # it cannot see.
        if not p.context_available:
            lines.append(
                _PROMPT["unavailable"]
            )
        lines += [
            f"Measures available: {', '.join(p.measure_names) or '(none)'}",
            f"Dimensions available: {', '.join(p.dimension_names) or '(none)'}",
            f"Filterable where fields: {_field_list(p.filterable_where_names, p)}",
            f"Sortable fields: {_field_list(p.sortable_names, p)}",
        ]
        if time_dims:
            lines.append(
                _PROMPT["date_dimensions"].format(
                    dimensions=', '.join(time_dims),
                )
            )
        if p.hierarchies:
            lines += [
                _PROMPT["hierarchies"],
            ]
            lines += [_format_hierarchy_line(entry) for entry in p.hierarchies]
        # R3 (Bug-7932) — per-attribute semantics catalogue. The bare name
        # lists above stay (many downstream rules and tests key off them); this
        # adds the aggregation / type / additivity / variant / description that
        # the SHAPE CONTRACT rules instruct the planner to honour. Rendered only
        # for measures/dimensions that survived persona filtering (p.*_names).
        measure_lines = [
            _measure_semantics_line(
                name,
                p.measure_metadata.get(name),
                _truncate_description(p.measure_descriptions.get(name)),
            )
            for name in p.measure_names
        ]
        if measure_lines:
            lines += ["", "Measure semantics (aggregation, type, additivity, variant):"]
            lines += measure_lines
        dimension_lines = [
            _dimension_semantics_line(
                name,
                p.dimensions.get(name)
                if isinstance(p.dimensions.get(name), dict)
                else None,
                _truncate_description(p.dimension_descriptions.get(name)),
                None if p.withhold_physical_metadata else p.dimension_definitions.get(name),
            )
            for name in p.dimension_names
        ]
        if dimension_lines:
            lines += ["", "Dimension semantics (type, grain, definition):"]
            lines += dimension_lines
        if p.description:
            lines += ["", "Model description:", p.description]
        if p.overview:
            lines += [""] + _format_descriptive_metadata_block(
                "Overview", p.overview
            )
        if p.analytical_capabilities:
            lines += [""] + _format_descriptive_metadata_block(
                "Analytical capabilities", p.analytical_capabilities
            )
        if p.abbreviation_conflict_rules:
            lines += [""] + _format_descriptive_metadata_block(
                "Abbreviation / conflict rules", p.abbreviation_conflict_rules
            )
        if p.example_questions:
            lines.append("")
            lines.append("Example questions:")
            for ex in p.example_questions[:system_snapshot_get('agent.example_questions')]:
                if not isinstance(ex, dict):
                    continue
                # Bug-7953 — example_questions is untyped JSONB; the eval
                # comparison module and the agent_config API both accept a
                # DICT-valued decomposition (structured expected plan), so the
                # renderer must normalise instead of assuming str (a dict here
                # crashed EVERY chat turn on the model with AttributeError).
                q = _coerce_prompt_text(ex.get("q"))
                d = _coerce_prompt_text(ex.get("decomposition"))
                if q:
                    lines.append(f"  - Q: {q}")
                if d:
                    lines.append(f"    decomposition: {d}")
        if p.calendar_aliases and not p.withhold_physical_metadata:
            lines += ["", "Calendar tables (date / period columns):"]
            for c in p.calendar_aliases[:system_snapshot_get('agent.calendar_aliases')]:
                if not isinstance(c, dict):
                    continue
                cols = [
                    f"{k}={v}"
                    for k, v in c.items()
                    if k.endswith("_column") and v
                ]
                lines.append(f"  - {c.get('table_name')} [{', '.join(cols)}]")
        if p.dimension_aliases:
            lines += ["", "Dimension aliases (alias -> canonical):"]
            for da in p.dimension_aliases[:system_snapshot_get('agent.dimension_aliases')]:
                if not isinstance(da, dict):
                    continue
                if da.get("is_base"):
                    continue
                lines.append(
                    f"  - '{da.get('alias')}' -> {da.get('canonical')}"
                )
        if p.dimension_value_hints:
            lines += [
                "",
                _PROMPT["source_statistics"],
            ]
            for dim_name in sorted(p.dimension_value_hints):
                ds = p.dimension_value_hints[dim_name]
                parts: list[str] = []
                if ds.null_ratio is not None and ds.null_ratio > 0:
                    parts.append(f"{ds.null_ratio:.1%} nulls")
                if ds.values:
                    parts.append(f"values: {', '.join(ds.values)}")
                elif ds.min_value is not None and ds.max_value is not None:
                    parts.append(f"range {ds.min_value} .. {ds.max_value}")
                if parts:
                    lines.append(f"  - {dim_name}: {' | '.join(parts)}")
        grouping_lines = field_grouping_lines(p.field_grouping, p.measure_names)
        if grouping_lines:
            lines += ["", *grouping_lines]
        if p.kpis:
            lines += [
                "",
                _PROMPT["kpis"],
            ]
            for k in p.kpis:
                label = k.display_name or k.name
                desc = f" — {k.description}" if k.description else ""
                cert = f" [{k.certification_status}]"
                lines.append(f"  - {label} (id: {k.id}){cert}{desc}")
                identity = {
                    "value_expression": getattr(k, "expression", None),
                    "value_measure": (getattr(p, "measure_name_by_id", {}) or {}).get(
                        str(getattr(k, "value_measure_id", None))
                    ),
                }
                lines.append(f"    Deployed value definition: {json.dumps(identity)}")
        if p.named_sets:
            lines += ["", _PROMPT["named_sets_heading"]]
            for ns in p.named_sets:
                label = ns.display_name or ns.name
                desc = f" — {ns.description}" if ns.description else ""
                cert = f" [{ns.certification_status}]"
                lines.append(f"  - {label} (id: {ns.id}){cert}{desc}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


_TERM_RESOLUTION_RULES = prompt_text("term_resolution_rules.txt")


def _card_ref(c: GlossaryCard) -> str:
    """Bug-7931 rendering detail — prefix the model slug, not the volatile UUID
    (fewer tokens, stable/legible cache prefix). Falls back to the UUID only
    when a slug is unavailable."""
    return c.model_slug or str(c.model_id)


def _render_card(c: GlossaryCard) -> str:
    syns = f" (aka {', '.join(c.synonyms)})" if c.synonyms else ""
    line = f"- [{_card_ref(c)}] {c.term}{syns}: {c.definition}"
    if c.sample_values:
        line += f" | values: {', '.join(c.sample_values)}"
    return line


def _format_alias_blocks(aliases: list[AliasMapBlock]) -> list[str]:
    blocks: list[str] = []
    for am in aliases:
        if not am.pairs:
            continue
        lines = [
            f"ALIAS MAP for model {am.model_id}:",
            _PROMPT["aliases"],
        ]
        for phrase, canonical in sorted(am.pairs.items()):
            lines.append(f"  '{phrase}' -> {canonical}")
        blocks.append("\n".join(lines))
    return blocks


def _format_glossary_layer(
    cards: list[GlossaryCard],
    aliases: list[AliasMapBlock],
    term_index: list[GlossaryTermIndexEntry] | None = None,
    full_glossary: bool = False,
    retrieval_only: bool = False,
    *, include_rules: bool = True,
) -> str:
    """Render term resolution rules and the budgeted catalogue or index."""
    blocks: list[str] = []
    if term_index:
        lines = [
            "",
            _PROMPT["glossary_index"],
            _PROMPT["glossary_lookup"],
        ]
        for t in term_index:
            ref = t.model_slug or str(t.model_id)
            syns = f" (aka {', '.join(t.synonyms)})" if t.synonyms else ""
            lines.append(f"- [{ref}] {t.term}{syns}")
        blocks.append("\n".join(lines))
    if cards:
        heading = (
            _PROMPT["glossary_cards"]
            if full_glossary
            else "GLOSSARY CARDS (matched to the current question by relevance):"
        )
        lines = [
            "",
            heading,
            _PROMPT["glossary_hints"],
        ]
        for c in cards:
            lines.append(_render_card(c))
        blocks.append("\n".join(lines))
    blocks.extend(_format_alias_blocks(aliases))
    if retrieval_only:
        # Mode 3 (review R2 finding 4) — the glossary EXISTS but is too large
        # even to index; without this line the prefix would claim "(no glossary
        # ... content)" while definitions actually arrive per-question, a
        # contradictory instruction pair.
        blocks.append(
            _PROMPT["glossary_missing"]
        )
    if not blocks:
        blocks.append("(no glossary or alias map content)")
    if include_rules:
        blocks.insert(0, _TERM_RESOLUTION_RULES)
    return "\n\n".join(blocks)


def _format_grounding_matches(cards: list[GlossaryCard]) -> str:
    """RG (Bug-7931) — the PER-TURN suffix rendering of score>0 retrieved
    glossary cards (two-tier mode). Placed in the user prompt, after the stable
    system prefix, so per-question content never breaks the cacheable prefix."""
    if not cards:
        return ""
    # The ``## GROUNDING MATCHES`` heading is added by BOTH consumers (the
    # planner user suffix in ``assemble_prompt`` and the judge evidence pack in
    # judge.py), so this block's own label must NOT repeat "GROUNDING MATCHES"
    # (it read as a duplicated heading). Keep only the descriptive guidance.
    lines = [
        _PROMPT["grounding"],
    ]
    for c in cards:
        lines.append(_render_card(c))
    return "\n".join(lines)



# Families the matcher can never select at runtime: `guards` are chosen by the
# platform, `review_table_coverage` is a documentation catalogue. Instructing the
# planner to formulate queries for them produces planning with no matching
# presentation, so they are never rendered even if a modeller adds text to them.
_NON_RUNTIME_SHAPE_FAMILIES = frozenset({"guards", "review_table_coverage"})

def _format_query_shapes_layer(entries, question_patterns: list[dict[str, Any]] | None = None) -> str:
    """Render shape and question-pattern metadata for the planner.

    Conditions come from structured match fields; free text only says how to
    formulate the query. Presentation is narrator-owned (Bug-10119) — this
    layer must not advertise charts or "Presented as…".
    """
    lines: list[str] = [
        _PROMPT["shapes"],
        "",
    ]
    budget = cap = system_snapshot_get("agent.query_shapes_chars")
    dropped = 0
    for entry in entries:
        if not entry.planner_instructions:
            continue
        if entry.family in _NON_RUNTIME_SHAPE_FAMILIES:
            continue
        bullet = (
            f"- {entry.id}: applies when {_describe_match(entry.match)}. "
            f"{entry.planner_instructions}"
        )
        if len(bullet) > budget:
            dropped += 1
            continue
        budget -= len(bullet)
        lines.append(bullet)
    if dropped:
        logger.warning(
            "Query shapes prompt section truncated: %d entries exceeded the %d character cap",
            dropped, cap,
        )
    if len(lines) == 2:
        lines.append("No shape-specific rules configured.")
    patterns = _format_question_patterns(question_patterns or [])
    if patterns:
        lines += ["", patterns]
    return "\n".join(lines)


def _format_question_patterns(patterns: list[dict[str, Any]]) -> str:
    """Planner-only semantic question patterns from the shape registry."""
    if not patterns:
        return ""
    lines = [
        _PROMPT["patterns"],
    ]
    budget = cap = system_snapshot_get("agent.question_patterns_chars")
    example_limit = system_snapshot_get("agent.pattern_examples")
    dropped = 0
    for entry in patterns:
        pattern_id = entry.get("id")
        recipe = entry.get("recipe_kind")
        description = entry.get("description")
        slots = entry.get("required_slots") or []
        evidence = entry.get("required_evidence") or []
        instructions = entry.get("planner_instructions")
        examples = entry.get("examples") or []
        if not isinstance(pattern_id, str) or not isinstance(recipe, str):
            continue
        bullet = (
            f"- {pattern_id}: recipe_kind={recipe}; slots={', '.join(slots)}. "
            f"evidence={', '.join(evidence)}. {description or ''}"
        ).strip()
        if examples:
            bullet += f" Examples: {'; '.join(str(item) for item in examples[:example_limit])}."
        if isinstance(instructions, str) and instructions.strip():
            bullet += f" {instructions.strip()}"
        if len(bullet) > budget:
            dropped += 1
            continue
        budget -= len(bullet)
        lines.append(bullet)
    if dropped:
        logger.warning(
            "Question patterns prompt section truncated: %d entries exceeded the %d character cap",
            dropped, cap,
        )
    return "\n".join(lines)


def _describe_match(match: dict) -> str:
    parts: list[str] = []
    for key, label in (("temporal", "date/period column"), ("categories", "category column"), ("values", "measure")):
        if key in match:
            n = match[key]
            parts.append(f"{n} {label}{'s' if n != 1 else ''}")
    if "min_values" in match or "max_values" in match:
        low = match.get("min_values", 1)
        high = match.get("max_values")
        if high is not None:
            parts.append(f"{low} to {high} measure{'s' if high != 1 else ''}")
        else:
            parts.append(f"at least {low} measure{'s' if low != 1 else ''}")
    if match.get("axes") == 0:
        parts.append("no grouping columns")
    return ", ".join(parts) or "any result"


# R7 (F8, SOFTENED) — replayed-answer markup stripping.
#
# The spec's final softened R7 keeps RAW answer replay in the recent window
# (follow-ups such as "those top merchants" / "the second one" resolve against
# the prior ANSWER TEXT, not only the previous plan — truncating it would turn
# answerable follow-ups into clarifies or guesses). The ONLY safe reduction the
# spec allows is dropping formatting boilerplate: HTML markup in html/rich_html
# answers, markdown bold/list syntax in markup answers — which carries no
# referent values. This is a display-layer transform ONLY: every character that
# could be a referent — numbers, currency, percentages, entity names, dates,
# labels — is preserved verbatim, and nothing is length-capped or truncated.
#
# The passes are GATED BY OUTPUT FORMAT (review R1 finding 1): a plain/json
# answer may legitimately contain "<", ">", "*", or "_" as content ("amount
# < 1000", "customer_id", "3*4"), so running the strip there would corrupt
# referents — the exact failure class R7 exists to prevent. Only formats whose
# narrator was INSTRUCTED to emit markup get the matching strip.
_MARKUP_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# Inline tag pass (review R2 finding 1 + R3 finding 1 + R4 finding 1): a
# KNOWN-TAG whitelist of genuinely INLINE tags only, newline-excluded —
# exactly the discipline the block/cell passes already use. A bare `<[^>]+>`
# deleted referent spans whenever an html answer carried unescaped comparison
# prose ("<1% but >2%" lost the 1%, and `[^>]` crossing newlines could swallow
# whole intervening lines); even letter-anchored, "price<cost and qty>0" fused
# into "price0". The narrator's html/rich_html instructions emit a fixed
# structural vocabulary, so only recognised tag names are stripped; anything
# else ("<cost ...>") is NOT markup and stays as literal text — fail-safe
# residue, never referent loss. Only tags that legitimately sit MID-WORD or
# mid-phrase may be deleted to empty; boundary-bearing tags (section, header,
# hr, img, ...) live in the block/space passes below, or fusing "A: 1B: 2"
# would re-open the referent-fusion class. Single-letter tags (b/i/u/s/a)
# match only in their exact attribute-less form: with an attribute tail
# allowed, prose like "qty<b and c>2" would fuse into "qty2" — the same
# wrong-numbers class the whitelist exists to close.
_MARKUP_TAG_RE = re.compile(
    r"</?(?:strong|em|span|code|small|sup|sub|mark)\b[^>\n]*>"
    r"|</?(?:b|i|u|s|a)>",
    re.IGNORECASE,
)
# Block/list/sectioning tags whose removal must leave a LINE boundary so
# adjacent referent values (a merchant name and its figure, two list items,
# "Q2 Results" and "Revenue: USD 500") do not fuse when the surrounding tags
# are stripped (R4 finding 1 moved section/article/header/footer/hr/caption
# here from the delete-to-empty inline pass; blockquote/pre/tfoot added for
# common off-script LLM emissions). Newline excluded from the tag body for
# the same reason as the inline pass.
_MARKUP_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|br|li|ul|ol|tr|thead|tbody|tfoot|table|h[1-6]"
    r"|section|article|header|footer|hr|caption|blockquote|pre)\b[^>\n]*>",
    re.IGNORECASE,
)
# WORD-boundary tags become a single space, not a newline: table cells stay on
# one row line but remain word-separated, and <img> can sit mid-sentence
# without fusing its neighbours ("See chart<img ...>Total 500").
_MARKUP_CELL_TAG_RE = re.compile(r"</?(?:th|td|img)\b[^>\n]*>", re.IGNORECASE)
# NOTE on tag-regex scope: the tag regexes do not honour ">" inside quoted
# attribute values. The narrator's html/rich_html instructions emit
# attribute-less structural tags only (<p>, <strong>, <ul>, <li>, <table>,
# ...), so quoted-attribute ">" does not occur in practice; an attribute-aware
# regex (nested quoted alternation) is ambiguous and risks catastrophic
# backtracking on unclosed "<" in model output, which is the worse failure.
# Worst case for exotic markup is a deleted single-line tag-shaped span or
# residual junk text; the letter anchor and newline exclusion keep ordinary
# comparison prose and multi-line content out of reach.
#
# Markdown emphasis markers (**bold**, __b__, *italic*, _i_) around inline
# text. Delimiter-run boundaries (review R1 finding 2): the opening marker
# must not be preceded by a word character or another marker, and the closing
# marker must not be followed by one — so intra-word "_"/"*" never pair up
# ("customer_id and product_id", "3*4 and 5*6" are content, not emphasis; a
# naive pairing regex silently fused them into "customerid" / "34").
_MARKDOWN_EMPHASIS_RE = re.compile(
    r"(?<![\w*_])(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1(?![\w*_])"
)
# Leading markdown list bullets ("- ", "* ", "+ ") at the start of a line.
_MARKDOWN_BULLET_RE = re.compile(r"(?m)^[ \t]*[-*+][ \t]+")

# Formats whose narrator instructions request HTML / markdown markup (see
# narrate.py _format_instructions). Everything else replays verbatim.
_HTML_ANSWER_FORMATS = frozenset({"html", "rich_html"})
_MARKDOWN_ANSWER_FORMATS = frozenset({"markup"})


def _strip_answer_markup(text: str, output_format: str = "plain") -> str:
    """Strip formatting markup from a replayed answer, preserving referents.

    R7 (F8): removes the presentation boilerplate the narrator was instructed
    to emit for *output_format*, so the recent-window replay carries the
    answer's business content only. It NEVER truncates and NEVER drops textual
    content between markers — only markup characters are removed.

    Format gating (review R1 finding 1): HTML passes run only for
    html/rich_html answers; markdown passes only for markup answers; plain and
    json answers are returned VERBATIM (they may contain "<", "*", "_" as real
    content). ``output_format`` is the format the turn was written in
    (``AgentTurn.answer_output_format``, Bug-8262); a turn written before
    that was recorded has no known format and is replayed verbatim.
    """
    if not text:
        return text
    if output_format in _HTML_ANSWER_FORMATS:
        # 1. HTML comments -> removed whole (their "-->" would otherwise
        #    leave residue after the tag pass).
        out = _MARKUP_COMMENT_RE.sub(" ", text)
        # 2. Block/list tags -> newline boundary (keep items separable, in
        #    order, so "the second one" stays resolvable).
        out = _MARKUP_BLOCK_TAG_RE.sub("\n", out)
        # 3. Table cell tags -> space boundary (cells stay on one row line).
        out = _MARKUP_CELL_TAG_RE.sub(" ", out)
        # 4. Remaining inline tags (<strong>, <em>, <span>, ...) -> removed,
        #    their text content is preserved.
        out = _MARKUP_TAG_RE.sub("", out)
        # 5. Decode HTML entities so referent values read correctly
        #    (&amp; -> &, &pound; -> £, &#39; -> '). AFTER tag removal, so an
        #    entity can never re-introduce a "<" mistaken for a tag.
        out = _html.unescape(out)
        # 6. Collapse ONLY the whitespace the tag removal introduced: trim per
        #    line, drop now-blank lines, keep single-newline joins so every
        #    referent survives and multi-item answers stay legible.
        kept = [ln.strip() for ln in out.splitlines()]
        return "\n".join(ln for ln in kept if ln).strip()
    if output_format in _MARKDOWN_ANSWER_FORMATS:
        # Emphasis unwrap + leading-bullet removal only; line structure is
        # already content-bearing in markdown, so no whitespace collapse.
        # Bounded re-application (review R2 NIT): nested emphasis
        # ("**bold *ital* bold**") exposes the inner pair only after the outer
        # unwrap; each pass only removes marker pairs (never content) and the
        # boundary guards apply on every pass, so repetition is safe. Bounded
        # so pathological marker soup can never loop.
        out = text
        for _ in range(3):
            unwrapped = _MARKDOWN_EMPHASIS_RE.sub(r"\2", out)
            if unwrapped == out:
                break
            out = unwrapped
        return _MARKDOWN_BULLET_RE.sub("", out)
    # plain / json / unknown — replay verbatim (R7: keep raw answer replay).
    return text


def _format_history(
    turns: list[AgentTurn],
    session_history_depth: int = _DEFAULT_DEPTH,
    disclosure_text: str | None = None,
    withheld_turn_ids: set[UUID] | frozenset[UUID] = frozenset(),
) -> str:
    if not turns:
        return "(first turn — no prior context)"
    boundary = _truncation_boundary(turns, session_history_depth)
    lines: list[str] = []
    last_query_plan: dict | None = None
    for i, t in enumerate(turns):
        if i < boundary:
            lines.append(
                f"[earlier question] (turn {t.turn_index + 1}): {t.user_message}"
            )
        else:
            lines.append(f"User (turn {t.turn_index + 1}): {t.user_message}")
            if t.answer_text or getattr(t, "status", None) == "error":
                if t.id in withheld_turn_ids or ((getattr(t, "llm_plan", None) or {}).get("diagnostics") or {}).get(
                    "ai_disclosure"
                ) == "result_values_withheld":
                    lines.append(f"Assistant: {HISTORY_WITHHELD_ANSWER}")
                    continue
                # Disclosure removal first (it may itself carry markup that the
                # config stores verbatim), then the R7 format-gated markup
                # strip on the residue (no-op for plain/json formats).
                answer = (
                    safe_persisted_error_answer(t)
                    if getattr(t, "status", None) == "error" else t.answer_text
                )
                if disclosure_text:
                    answer = answer.replace(disclosure_text, "").rstrip()
                # Bug-8262: the turn's own format, never the project's current
                # one; unknown (older turns) replays verbatim.
                answer = _strip_answer_markup(
                    answer, getattr(t, "answer_output_format", None) or "plain"
                )
                if answer:
                    lines.append(f"Assistant: {answer}")
        # Failed plans may contain legacy provider diagnostics rather than
        # query context. Keep the last successful plan for follow-ups.
        if getattr(t, "status", None) == "error" or t.id in withheld_turn_ids:
            continue
        plan = getattr(t, "llm_plan", None)
        if plan and isinstance(plan, dict):
            last_query_plan = plan

    if last_query_plan:
        plan_to_show = _normalise_previous_plan(last_query_plan)
        plan_json = json.dumps(plan_to_show, indent=2)
        lines.append("")
        lines.append(_PROMPT["previous_plan_heading"])
        lines.append(plan_json)
        lines.append("")
        lines.append(
            _PROMPT["previous_plan"]
        )
    return "\n".join(lines)


def _normalise_previous_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Render a stored LLM plan in the canonical nested shape for replay.

    Intake 2026-07-21-format-history-mutates-orm-llm-plan (root-cause fix,
    consistent with Bug-7935 / ``_apply_persona_filter``'s copy-on-write):
    ``plan`` is the SHARED ORM ``AgentTurn.llm_plan`` mapping. The old
    ``dict(plan)`` was a shallow copy, so ``q["where"] = q.pop("filters")`` and
    the ``setdefault`` calls mutated the SAME nested ``query`` dict the ORM row
    holds — an in-session reader of that turn then saw a silently migrated plan
    (``filters`` renamed to ``where``, empty ``having``/``sort`` injected). We
    ``deepcopy`` the whole plan first so every nested container is our own; the
    input object is never touched. The migration is thus a pure render-time
    transform on a private copy, matching the copy-on-write invariant Lane B
    established for persona filtering.
    """
    plan_to_show = copy.deepcopy(plan)
    # Bug-10812: the reuse and review markers are turn evidence, not part of the plan.
    plan_to_show.pop("presentation_reuse", None)
    plan_to_show.pop("_async_review", None)
    if "tool" in plan_to_show:
        tool_name = plan_to_show.pop("tool")
        if tool_name in plan_to_show:
            plan_to_show = {tool_name: plan_to_show[tool_name]}
        elif tool_name in ("query", "compound_query"):
            plan_to_show = {tool_name: {k: v for k, v in plan_to_show.items()}}
    if "query" in plan_to_show and isinstance(plan_to_show["query"], dict):
        q = plan_to_show["query"]
        if "filters" in q and "where" not in q:
            q["where"] = q.pop("filters")
        q.setdefault("having", [])
        q.setdefault("sort", [])
    return plan_to_show


def _latest_previous_plan(
    turns: list[AgentTurn], withheld_turn_ids: set[UUID] | frozenset[UUID] = frozenset(),
) -> dict[str, Any] | None:
    for turn in reversed(turns):
        if getattr(turn, "status", None) == "error" or turn.id in withheld_turn_ids:
            continue
        plan = getattr(turn, "llm_plan", None)
        if isinstance(plan, dict):
            return _normalise_previous_plan(plan)
    return None






def _persona_field_scopes(
    profiles: list[_ModelProfile],
) -> dict[UUID, PersonaFieldScope]:
    """F-023-08 — capture the post-filter effective field names so the
    execution chokepoint enforces exactly what the prompt exposes. An
    empty include list in the scope row means full model access, which
    ``_apply_persona_filter`` already widened to the full lists."""
    return {
        p.id: PersonaFieldScope(
            measures=frozenset(p.measure_names),
            dimensions=frozenset(p.dimension_names),
        )
        for p in profiles
    }


def _apply_model_pin(
    profiles: list[_ModelProfile],
    allow_ids: list[UUID],
    primary_model_id: UUID | None,
    pinned_model_id: UUID | None,
) -> tuple[list[_ModelProfile], list[UUID], UUID | None]:
    """F-024 — apply a per-conversation model pin (fail-safe, never widening).

    When ``pinned_model_id`` names a model that survived the allow-list + persona
    filter (i.e. it is in ``allow_ids``), narrow the agent to that single model:
    profiles and allow-list collapse to it, and it becomes the effective primary.
    The narrowed ``allow_ids`` flows into the pipeline's allow-list enforcement,
    so query execution is restricted to the pinned model too.

    A pin outside ``allow_ids`` never widens access: this function leaves the
    scope unchanged, and the pipeline then REFUSES the turn with the reason
    (Bug-10077) rather than answering from the project default, because the
    add-in shows the pinned model as the one being asked. ``None`` pin is a
    no-op. Returns ``(profiles, allow_ids, effective_primary_id)``.
    """
    if pinned_model_id is not None and pinned_model_id in allow_ids:
        return (
            [p for p in profiles if p.id == pinned_model_id],
            [pinned_model_id],
            pinned_model_id,
        )
    return profiles, allow_ids, primary_model_id


def _apply_embed_model_scope(
    allow_ids: list[UUID],
    embed_model_ids: list[str] | None,
) -> list[UUID]:
    """Bug-6575 — defense-in-depth prompt hygiene for embed tokens.

    An embed token may carry a ``model_ids`` allow-list (list of lowercased
    model-UUID strings) restricting which models the embed user may use. The
    AUTHORITATIVE query-time enforcement lives at the query-router
    (``enforce_model_scope``): a restricted embed user cannot execute a query
    against a disallowed model regardless of this function. This helper is an
    ADDITIONAL, earlier filter that keeps the NAMES and metadata of restricted
    models out of the LLM prompt in the first place, so the planner is never
    shown models the caller could not query anyway.

    Intersect the project allow-list with the embed token's ``model_ids``.
    ``None`` means the token places no model restriction (a non-embed caller,
    or an embed token minted without a ``model_ids`` claim) and the allow-list
    is returned unchanged. The result is order-preserving on ``allow_ids`` and
    can only ever NARROW it — an embed token can never widen access to a model
    that is not on the project allow-list. UUID comparison is done on the
    lowercased string form to match how the middleware normalises the claim.
    """
    if embed_model_ids is None:
        return allow_ids
    permitted = set(embed_model_ids)
    return [mid for mid in allow_ids if str(mid).lower() in permitted]


def _narrow_profile(
    p: _ModelProfile,
    measure_names: set[str],
    dimension_names: set[str],
) -> _ModelProfile:
    """Return a COPY of *p* restricted to exactly these field names.

    The one narrowing implementation every scope in this module goes through.
    Both sets are AUTHORITATIVE: a name absent from them is absent from the
    returned profile, and an empty set narrows to nothing. Callers that mean
    "this scope places no restriction" pass the profile's own full lists, so
    the widening decision is made where the scope's semantics are known and can
    never be inherited by accident here.

    Bug-7935 — the narrowing must NOT mutate the source ``_ModelProfile`` in
    place. Profiles are loaded once and may be shared/reused across concurrent
    requests; mutating ``measure_names``/``dimension_names``/``dimensions`` on
    the shared object would leak one persona's field scope into another
    request's prompt (field suppression or, worse, exposure). Every narrowed
    value here is built as a NEW list/dict and applied to a COPY of the profile
    (``dataclasses.replace``), so the input objects are never touched. The copy
    preserves all other fields — including Lane F's ``context_available`` and
    the R3 description maps — verbatim.

    ``measure_metadata`` is narrowed by the SAME measure scope. Cross-model
    reference measures live only in ``measure_metadata`` (never in the
    executable ``measure_names``), so leaving metadata unfiltered leaked
    scope-excluded cross-model measure NAMES through the model layer's "not
    directly queryable" disclosure line.
    """
    kept_measures = [m for m in p.measure_names if m in measure_names]
    kept_dimensions = [d for d in p.dimension_names if d in dimension_names]
    kept_measure_metadata = {
        name: meta
        for name, meta in p.measure_metadata.items()
        if name in measure_names
    }
    kept_dimension_meta = {
        name: meta
        for name, meta in p.dimensions.items()
        if name in dimension_names
    }
    visible = set(kept_measures) | set(kept_dimensions)
    # Bug-10270 (owner decision 2026-09-23): no prompt section may carry an
    # attribute outside the caller's surface. Every attribute-bearing field
    # is narrowed here, the one narrowing implementation.
    restricted = p.surface_restricted or (
        len(kept_measures) < len(p.measure_names)
        or len(kept_dimensions) < len(p.dimension_names)
    )
    kept_dim_set = set(kept_dimensions)
    kept_measure_set = set(kept_measures)
    # KPIs and named sets are offered by their owner's served lists
    # (_scoped_derived_catalogues), never by comparing names here.
    kpis = p.kpis
    named_sets = p.named_sets
    if restricted and not p.derived_catalogue_bound:
        # No served-list verdict means no derived objects, never a second
        # visibility rule inferred from their expression or field names.
        kpis = []
        named_sets = []
    return replace(
        p,
        surface_restricted=restricted,
        measure_names=kept_measures,
        dimension_names=kept_dimensions,
        dimensions=kept_dimension_meta,
        dimension_value_hints={
            name: stats for name, stats in p.dimension_value_hints.items()
            if name in kept_dim_set
        },
        calendar_aliases=(
            [] if restricted or not p.physical_metadata_disclosed else p.calendar_aliases
        ),
        dimension_aliases=[
            da for da in p.dimension_aliases
            if isinstance(da, dict)
            and da.get("canonical") in kept_dim_set
            and (da.get("is_base") or da.get("alias") in kept_dim_set)
        ],
        measure_descriptions={
            n: d for n, d in p.measure_descriptions.items() if n in kept_measure_set
        },
        dimension_descriptions={
            n: d for n, d in p.dimension_descriptions.items() if n in kept_dim_set
        },
        measure_name_by_id={
            i: n for i, n in p.measure_name_by_id.items() if n in kept_measure_set
        },
        kpis=kpis,
        named_sets=named_sets,
        overview=None if restricted else p.overview,
        description=None if restricted else p.description,
        analytical_capabilities=None if restricted else p.analytical_capabilities,
        abbreviation_conflict_rules=(
            None if restricted else p.abbreviation_conflict_rules
        ),
        example_questions=[] if restricted else p.example_questions,
        hierarchies=_narrow_hierarchies(p.hierarchies, set(kept_dimensions)),
        dimension_definitions={
            name: sql for name, sql in p.dimension_definitions.items()
            if name in dimension_names
        },
        dimension_fingerprints={
            fingerprint: name for fingerprint, name in p.dimension_fingerprints.items()
            if name in dimension_names
        },
        physical_columns={
            name: column for name, column in p.physical_columns.items()
            if name in dimension_names
        },
        measure_metadata=kept_measure_metadata,
        filterable_where_names=[
            n for n in p.filterable_where_names if n in visible
        ],
        sortable_names=[n for n in p.sortable_names if n in visible],
    )


def _visible_alias_maps(
    aliases: list[AliasMapBlock], profiles: list[_ModelProfile],
) -> list[AliasMapBlock]:
    """Bug-10270: alias pairs only for surface attributes of surface models."""
    visible = {
        p.id: set(p.measure_names) | set(p.dimension_names) for p in profiles
    }
    kept: list[AliasMapBlock] = []
    for am in aliases:
        names = visible.get(am.model_id)
        if names is None:
            continue
        pairs = {k: v for k, v in am.pairs.items() if v in names}
        if pairs:
            kept.append(replace(am, pairs=pairs))
    return kept



def _apply_executor_surface(
    profiles: list[_ModelProfile],
    surfaces: dict[UUID, ExecutorModelSurface],
) -> list[_ModelProfile]:
    """Narrow the grounding catalogue to what the EXECUTOR will accept.

    Bug-9897 / persona-layering rule 4, audit row A45. The agent's catalogue
    and the agent's executor must be the same surface for the same identity.
    ``surfaces`` is the query-router's own verdict for this caller (model
    persona star bind over the deployed shape), obtained through
    ``exec/model_surface.load_executor_surfaces``.

    Fail closed twice: a model with no
    verdict is dropped, and so is one the executor accepts no measure for,
    because a model the caller cannot measure is not a model they can be
    grounded on.
    """
    kept: list[_ModelProfile] = []
    for p in profiles:
        surface = surfaces.get(p.id)
        if surface is None:
            continue
        if not surface.measure_names:
            logger.info(
                "Bug-9897: the query-router accepts no measure on model %s for "
                "this caller; dropping it from the grounding catalogue.", p.id,
            )
            continue
        # The governed endpoint also returns authorized reference measures.
        # Never re-add metadata names absent from its persona/CLS verdict.
        kept.append(replace(
            _narrow_profile(
                replace(p, physical_metadata_disclosed=surface.physical_metadata_disclosed),
                set(surface.measure_names),
                set(surface.dimension_names),
            ),
            field_grouping=surface.grouping,
        ))
    return kept




def _estimate_tokens(text: str) -> int:
    """Cheap token estimate (chars/4) — no tokenizer dependency. Used only to
    size the glossary attention budget, where an approximate ceiling is
    sufficient (the budget is an attention guard, not a billing meter)."""
    return (len(text) + 3) // 4


@dataclass
class _GlossaryGrounding:
    """The resolved glossary content for one turn under the RG attention-budget
    policy. ``prefix_cards`` / ``term_index`` render in the user catalogue;
    ``suffix_cards`` render in the PER-TURN user suffix (two-tier mode only).
    ``retrieval_only`` marks mode 3 (glossary exists but is too large even to
    index) so the prefix can disclose that definitions arrive per-question
    instead of claiming there is no glossary content."""
    prefix_cards: list[GlossaryCard]
    term_index: list[GlossaryTermIndexEntry]
    suffix_cards: list[GlossaryCard]
    full_glossary: bool
    retrieval_only: bool = False


def _term_index_tokens(term_index: list[GlossaryTermIndexEntry]) -> int:
    text = "\n".join(
        f"- [{t.model_slug or t.model_id}] {t.term}"
        f"{' (aka ' + ', '.join(t.synonyms) + ')' if t.synonyms else ''}"
        for t in term_index
    )
    return _estimate_tokens(text)


def _resolve_glossary_grounding(
    full_cards: list[GlossaryCard],
    user_message: str,
    history_text_for_retrieval: str,
    budget_tokens: int,
) -> _GlossaryGrounding:
    """RG (Bug-7931) — size-based, uniform-across-turns glossary policy
    (spec 3.4). Split the always-present catalogue from per-turn matches.

    1. Full glossary in the user catalogue when it fits the attention budget
       (retrieval disabled — no per-turn miss risk on any turn).
    2. Over budget: a compact always-on term index in the prefix + score>0
       retrieved cards in the per-turn suffix.
    3. Term index itself over budget: retrieval-only (score>0) in the suffix.

    The term index and relevance retrieval use the same admitted cards.
    """
    if not full_cards:
        return _GlossaryGrounding([], [], [], full_glossary=False)

    full_text = "\n".join(_render_card(c) for c in full_cards)
    if _estimate_tokens(full_text) <= budget_tokens:
        # Mode 1 — full glossary in the user catalogue, no retrieval.
        return _GlossaryGrounding(full_cards, [], [], full_glossary=True)

    term_index = term_index_from_cards(full_cards)
    # A3 approved question-dependent retrieval boundary (Bug-10109).
    # The result is candidate grounding evidence only; the planner resolves meaning.
    retrieved = score_cards(
        full_cards, user_message, history_text_for_retrieval
    )
    if _term_index_tokens(term_index) <= budget_tokens:
        # Mode 2 — always-on term index + score>0 retrieved cards in suffix.
        return _GlossaryGrounding([], term_index, retrieved, full_glossary=False)
    # Mode 3 — retrieval-only in the suffix (glossary too large even to index).
    return _GlossaryGrounding(
        [], [], retrieved, full_glossary=False, retrieval_only=True
    )


def _catalogue_scope_params(mid: str, personas: dict, groups: dict) -> list[tuple[str, str]]:
    params = []
    if personas.get(mid):
        params.append(("persona_id", personas[mid]))
    if groups.get(mid):
        params.append(("fact_group_id", groups[mid]))
    params.extend(("model_persona", f"{other}:{pid}") for other, pid in sorted(personas.items())
                  if other != mid and pid)
    params.extend(("model_fact_group", f"{other}:{gid}") for other, gid in sorted(groups.items())
                  if other != mid and gid)
    return params


async def _scoped_derived_catalogues(profiles, project_id, token, personas, groups):
    """Consume served KPI/set visibility and named-set certification."""
    headers = {"Authorization": f"Bearer {token}", **internal_request_headers()}
    scoped = []
    async with httpx.AsyncClient(timeout=system_snapshot_get("agent.catalogue_timeout_seconds")) as client:
        for profile in profiles:
            mid = str(profile.id)
            params = [("deployed_only", "true"), *_catalogue_scope_params(mid, personas, groups)]
            catalogues = {}
            for family in ("kpis", "named-sets"):
                url = f"{get_settings().MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models/{mid}/{family}"
                try:
                    response = await client.get(url, headers=headers, params=params)
                    response.raise_for_status()
                    rows = response.json()
                    if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("id") for row in rows):
                        raise ValueError("Invalid served catalogue")
                    catalogues[family] = {str(row["id"]): row for row in rows}
                except (httpx.HTTPError, ValueError) as exc:
                    raise ExecutorSurfaceUnavailable([profile.id], ["Scoped catalogue unavailable"]) from exc
            kpis = [item for item in profile.kpis if str(item.id) in catalogues["kpis"]]
            named_sets = []
            named_set_catalogue_narrowed = False
            for item in profile.named_sets:
                row = catalogues["named-sets"].get(str(item.id))
                if row is None:
                    named_set_catalogue_narrowed = True
                    continue
                certification = row.get("certification_status")
                if not isinstance(certification, str):
                    raise ExecutorSurfaceUnavailable([profile.id], ["Scoped catalogue unavailable"])
                if certification != "deprecated":
                    named_sets.append(replace(item, certification_status=certification))
            served = replace(
                profile, derived_catalogue_bound=True,
                surface_restricted=(profile.surface_restricted or bool(groups)
                                    or len(kpis) != len(profile.kpis)
                                    or named_set_catalogue_narrowed),
                kpis=kpis, named_sets=named_sets,
            )
            # The derived verdict can narrow an otherwise complete field
            # catalogue. Reuse the existing free-text withholding owner too.
            scoped.append(_narrow_profile(
                served, set(served.measure_names), set(served.dimension_names),
            ))
    return scoped


async def _admit_grounding_profiles(profiles, project_id, jwt_token, choices, model_fact_groups):
    """Apply the same field and derived-object verdicts before serving profile text."""
    # Bug-10277: a busy router is not a permission verdict; let the turn say so.
    executor_surfaces = await load_executor_surfaces(
        [p.id for p in profiles], jwt_token, choices, raise_on_transient=True,
        **({"model_fact_groups": model_fact_groups} if model_fact_groups else {}),
    )
    # Retain definitions only until their served-list owner answers below;
    # field narrowing must not derive a competing KPI/named-set policy.
    profiles = _apply_executor_surface(
        [replace(p, derived_catalogue_bound=True) for p in profiles], executor_surfaces,
    )
    if model_fact_groups and set(model_fact_groups) - {str(p.id) for p in profiles}:
        raise RequestedGroupUnavailable("The selected model/fact-group context is unavailable.")
    return await _scoped_derived_catalogues(
        profiles, project_id, jwt_token, choices, model_fact_groups or {},
    )


async def assemble_prompt(
    db: AsyncSession,
    cfg: ProjectAgentConfig,
    conversation: AgentConversation,
    user_message: str,
    persona_id: UUID | None = None,
    pinned_model_id: UUID | None = None,
    exclude_turn_id: UUID | None = None,
    embed_model_ids: list[str] | None = None,
    jwt_token: str | None = None,
    shape_registry: list | None = None,
    model_personas: dict[str, str] | None = None,
    reference_instant: datetime | None = None,
    reference_dates: dict[str, tuple[str, date]] | None = None,
    model_fact_groups: dict[str, str] | None = None,
    include_selectable_catalogue: bool = False,
) -> PromptBundle:
    # Deterministic base order for the allow-list (cache-prefix byte-stability):
    # an unordered SELECT can return rows in a different order between calls,
    # which would reorder the AVAILABLE MODELS section and break the cacheable
    # system prefix. ``_load_model_profiles`` re-sorts profiles by
    # display_name/slug/id (the authoritative render order); this ORDER BY makes
    # the raw id list stable too so persona/pin derivations are deterministic.
    allow_q = await db.execute(
        select(ProjectAgentModel.model_id)
        .where(ProjectAgentModel.project_id == cfg.project_id)
        .order_by(ProjectAgentModel.model_id)
    )
    allow_ids: list[UUID] = [row for row in allow_q.scalars().all()]

    # Bug-6575 — narrow the project allow-list to the embed token's model_ids
    # BEFORE any model metadata is loaded, so restricted model names/profiles
    # are never assembled into the prompt (defense-in-depth for the router's
    # authoritative query-time enforce_model_scope). No-op for non-embed
    # callers (embed_model_ids is None).
    allow_ids = _apply_embed_model_scope(allow_ids, embed_model_ids)

    catalogue_model_ids = list(allow_ids)
    # Keep unpinned/unsupported-pin discovery and explicit multi-model group
    # context unchanged. For an enabled ordinary pin, fetch only the selected
    # query context now; model listing uses the existing catalogue owner later.
    model_catalogue_deferred = (
        pinned_model_id is not None
        and pinned_model_id in allow_ids
        and not model_fact_groups
        and not include_selectable_catalogue
    )
    if model_catalogue_deferred:
        allow_ids = _apply_embed_model_scope(allow_ids, [str(pinned_model_id)])

    profiles = await _load_model_profiles(db, cfg.project_id, allow_ids)

    # Bug-9897 / persona-layering rule 4, audit row A45 — the grounding
    # catalogue is the EXECUTOR's own answer, not a parallel list. Every query
    # the agent issues is enforced by the query-router against the model
    # ``Persona`` it resolves from this caller's JWT; ask that same authority
    # what it will accept and ground on exactly that. The ProjectPersona field
    # scope below may then only narrow further (owner decision 4.6(a)).
    # Fail closed: a model whose verdict cannot be obtained is dropped.
    # Bug-10098: only models that survived profile load (deployed) are asked.
    choices = dict(model_personas or {})
    if persona_id is not None:
        if pinned_model_id is None:
            raise ValueError("A model persona requires a selected model")
        choices[str(pinned_model_id)] = str(persona_id)
    profiles = await _admit_grounding_profiles(
        profiles, cfg.project_id, jwt_token, choices, model_fact_groups,
    )
    selectable_profiles = list(profiles)
    allow_ids = [p.id for p in profiles]
    # The prompt and the execution chokepoint now carry the SAME surface, for
    # every caller — not only for one holding a ProjectPersona.
    persona_field_scopes: dict[UUID, PersonaFieldScope] | None = (
        _persona_field_scopes(profiles)
    )

    # F-024 — per-conversation model pin. Restrict the agent to the single
    # pinned model (overriding both the project allow-list and primary_model_id)
    # ONLY if that model survived the allow-list + persona filter above. A stale
    # or out-of-scope pin is silently ignored, so the pin can never expand the
    # caller's access — it only narrows it. The narrowed allow_ids flows into the
    # pipeline's allow-list enforcement, so query execution is restricted too.
    profiles, allow_ids, effective_primary_id = _apply_model_pin(
        profiles,
        allow_ids,
        getattr(cfg, "primary_model_id", None),
        pinned_model_id,
    )
    # F-023-22 — honour session_history_depth (formerly clipped at 30).
    # F-023-16 — drop the current turn when the judge rebuilds the prompt.
    depth = getattr(cfg, "session_history_depth", _DEFAULT_DEPTH) or _DEFAULT_DEPTH
    history = await _conversation_history(
        db, conversation,
        max_turns=max(depth, system_snapshot_get("agent.history_window_turns")),
        exclude_turn_id=exclude_turn_id,
    )
    history = eligible_history(history)
    history_text_for_retrieval = " ".join(
        [t.user_message for t in history[-5:]]
    )

    # RG (Bug-7931) — attention-budget glossary policy (spec 3.4). The budget is
    # a config knob (default in Settings); direct attribute access so a
    # settings-wiring regression fails loudly instead of silently re-defaulting.
    glossary_budget = get_settings().AGENT_GLOSSARY_ATTENTION_BUDGET_TOKENS
    # Free-text cards remain withheld from narrowed agent contexts.
    cards = await list_glossary_cards(
        cfg.project_id,
        {p.id: (p.slug, _catalogue_scope_params(str(p.id), choices, model_fact_groups or {}))
         for p in profiles if not p.surface_restricted},
        {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()},
    )
    grounding = _resolve_glossary_grounding(
        cards, user_message, history_text_for_retrieval, glossary_budget,
    )
    aliases = _visible_alias_maps(
        await retrieve_alias_maps({p.id: p.alias_pairs for p in profiles}), profiles,
    )


    from src.chart_config import effective_chart_selector
    chart_selector = effective_chart_selector(cfg)

    # R1 (F1) — the CURRENT_DATE / relative-date block moves OUT of PROJECT
    # CONTEXT (the cacheable prefix) into the per-turn user DATE ANCHOR below,
    # so the system prefix survives day boundaries in the provider cache.
    # A project carries a name and no description of its own; the PROJECT
    # BRIEF written in the agent settings is its description.
    project = await db.get(Project, cfg.project_id)
    project_name = getattr(project, "display_name", None)
    project_context = _format_project_layer(
        cfg, include_date=False,
        project_name=project_name.strip() if isinstance(project_name, str) else None,
    )

    from src.planning.matcher import (
        effective_question_patterns,
        effective_shape_registry,
        project_shape_document,
    )
    shape_document = project_shape_document(cfg)
    shape_entries = shape_registry if shape_registry is not None else effective_shape_registry(shape_document)
    question_patterns = effective_question_patterns(shape_document)

    # R2 (F2) — the planner system prompt as ordered (heading, body) sections.
    # This is the SINGLE source of truth: ``system`` is derived from it, and the
    # judge distils its evidence pack from it (keeping only the evidential
    # headings). No section text is authored twice, so the planner and judge can
    # never diverge. Heading strings match the ``## `` prefixes used verbatim by
    # the judge's evidential allow-list.
    system_sections: list[tuple[str, str]] = [
        ("## TASK", _TASK_PREAMBLE),
        ("## RUNTIME INPUT ROBUSTNESS", _RUNTIME_ROBUSTNESS),
        ("## PROJECT CONTEXT", project_context),
        ("## AVAILABLE MODELS", _model_rules()),
        ("## SELECTABLE MODEL CATALOGUE", "Use the catalogue in the user data for model discovery only."),
        ("## GROUNDING", _TERM_RESOLUTION_RULES),
        ("## QUERY SHAPES", _format_query_shapes_layer(shape_entries, question_patterns)),
        ("## OUTPUT FORMAT", make_tool_spec(chart_selector)),
    ]
    # Reproduce the prior sys_parts layout byte-for-byte: each section renders
    # as ``<heading>\n<body>`` and sections are separated by a blank line.
    sys_parts: list[str] = []
    for idx, (heading, body) in enumerate(system_sections):
        if idx > 0:
            sys_parts.append("")
        sys_parts += [heading, body]

    disclosure = (cfg.disclosure_text or "").strip()
    withheld_turn_ids = await withheld_history_turn_ids(db, history)
    history_text = _format_history(
        history,
        getattr(cfg, "session_history_depth", _DEFAULT_DEPTH),
        disclosure_text=disclosure or None,
        withheld_turn_ids=withheld_turn_ids,
        # R7 — gate the replay markup strip by the format the narrator was
        # instructed to emit. Current-config approximation: AgentTurn does not
        # persist a per-turn output format (see intake
        # 2026-07-21-replay-markup-strip-uses-current-output-format).
    )
    # Integration fix — compute the per-turn date anchor once so the SAME text
    # renders into the planner user suffix (below) and is surfaced on the bundle
    # for the judge (bundle.date_anchor), keeping the two anchored on one date.
    # Bug-10718 — one instant per turn (the judge rebuild passes the turn's
    # own); each model's date is derived from it in that model's timezone.
    reference_instant = reference_instant or datetime.now(timezone.utc)
    # A judge rebuild passes the dates this turn already resolved, so a
    # timezone setting changed during the turn cannot move the civil date.
    if reference_dates is None:
        reference_dates = {}
        for profile in profiles:
            reference_dates[str(profile.id)] = await _model_local_today(
                db, cfg.project_id, profile.id, reference_instant,
            )
    else:
        reference_dates = dict(reference_dates)
    primary_reference = reference_dates.get(str(effective_primary_id)) or (
        next(iter(reference_dates.values()), None)
    ) or await _model_local_today(
        db, cfg.project_id, effective_primary_id, reference_instant,
    )
    reference_groups: dict[tuple[str, date], list[str]] = {}
    for profile in profiles:
        reference_groups.setdefault(reference_dates[str(profile.id)], []).append(
            profile.display_name or profile.slug
        )
    date_anchor_text = _format_reference_anchor(
        list(reference_groups.items()) or [(primary_reference, [])],
        reference_instant,
    )
    _tz_name, _local_today = primary_reference
    narration_sys = _build_narration_system(cfg, _local_today, _tz_name, reference_instant)
    narration_by_model = {
        model_key: _build_narration_system(cfg, model_today, model_tz, reference_instant)
        for model_key, (model_tz, model_today) in reference_dates.items()
        if (model_tz, model_today) != primary_reference
    }
    # Separate trusted planner rules from catalogue prose and source values.
    # The judge consumes this very same evidence, including retrieved cards.
    catalogue = [
        ("## AVAILABLE MODELS", _format_model_layer(profiles, effective_primary_id, include_rules=False)),
        ("## SELECTABLE MODEL CATALOGUE", _format_model_catalogue_layer(
            selectable_profiles, effective_primary_id, deferred=model_catalogue_deferred,
        )),
        ("## GROUNDING", _format_glossary_layer(
            grounding.prefix_cards, aliases, term_index=grounding.term_index or None,
            full_glossary=grounding.full_glossary, retrieval_only=grounding.retrieval_only,
            include_rules=False,
        )),
    ]
    matches = _format_grounding_matches(grounding.suffix_cards)
    if matches:
        catalogue.append(("## GROUNDING MATCHES", matches))
    grounding_matches = "\n\n".join(
        f"{heading}\n{data_block(body)}" for heading, body in catalogue
    )
    user_parts = [
        "## DATE ANCHOR", date_anchor_text, "",
        grounding_matches, "",
        "## CONVERSATION HISTORY",
        _PROMPT["history_guidance"],
        data_block(history_text), "",
        "## CURRENT QUESTION", data_block(user_message),
    ]

    # Narration receives only question text, not the prior turn status or
    # answer. Passing a refused/error question here lets the narrator invent a
    # successful prior result (for example, claim that a refused total was
    # returned when answering a later average question). Give narration only
    # questions whose turns produced a usable answer. ``completed`` supports
    # legacy persisted rows; missing status keeps lightweight test fixtures
    # backward compatible.
    prior_questions = [
        t.user_message
        for t in history
        if t.user_message
        and getattr(t, "status", "ok") in {"ok", "completed"}
    ][-3:]
    previous_plan = _latest_previous_plan(history, withheld_turn_ids)

    return PromptBundle(
        system="\n".join(sys_parts),
        user="\n".join(user_parts),
        narration_system=narration_sys,
        allow_list_model_ids=allow_ids,
        model_profiles=profiles,
        previous_plan=previous_plan,
        prior_questions=prior_questions,
        persona_scopes=persona_field_scopes,
        model_personas=choices,
        model_fact_groups=dict(model_fact_groups or {}),
        system_sections=system_sections,
        shape_registry=shape_entries,
        grounding_matches=grounding_matches,
        date_anchor=date_anchor_text,
        selectable_model_profiles=selectable_profiles,
        catalogue_model_ids=catalogue_model_ids,
        model_catalogue_deferred=model_catalogue_deferred,
        reference_instant=reference_instant,
        reference_dates=reference_dates,
        narration_system_by_model=narration_by_model,
    )


# ---------------------------------------------------------------------------
# Bug-6556 — public facade for the selectable-models endpoint
# ---------------------------------------------------------------------------
# agent_config.py previously reached into the private _load_model_profiles,
# _load_persona_scopes, and _apply_persona_filter helpers.  This public
# function exposes the same logic through a stable interface so refactors
# inside the assembler do not silently break the endpoint.


@dataclass
class SelectableModelInfo:
    """Lightweight model descriptor returned to the selectable-models route."""
    id: UUID
    display_name: str
    slug: str = ""
    overview: str | None = None
    surface_restricted: bool = False
    example_questions: list[str] = field(default_factory=list)


async def load_selectable_models(
    db: AsyncSession,
    project_id: UUID,
    allow_list_ids: list[UUID],
    persona_id: UUID | None = None,
    embed_model_ids: list[str] | None = None,
    jwt_token: str | None = None,
    model_personas: dict[str, str] | None = None,
    raise_on_transient: bool = False,
    *,
    example_model_id: UUID | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> list[SelectableModelInfo]:
    """Return models from the allow-list, optionally narrowed by persona and by
    the embed token's model_ids allow-list.

    Bug-6575 — the embed model-scope intersection runs first (and never loads
    metadata for excluded models), so the in-chat model picker can only offer
    models the embed caller is actually entitled to query, matching what
    ``assemble_prompt`` puts in front of the LLM.

    Bug-9897 — that "matching" is now load-bearing rather than incidental: the
    picker runs the SAME executor-surface resolution the assembler runs, so it
    cannot offer a model the agent would then drop from its grounding
    catalogue. The two lists are built from one authority in one order.
    """
    allow_list_ids = _apply_embed_model_scope(allow_list_ids, embed_model_ids)
    if example_model_id is not None:
        if example_model_id not in allow_list_ids:
            return []
        requested = [mid for mid in allow_list_ids
                     if mid == example_model_id or str(mid) in (model_fact_groups or {})]
        profiles = await _admit_grounding_profiles(
            await _load_model_profiles(db, project_id, requested),
            project_id, jwt_token, model_personas or {}, model_fact_groups,
        )
        profiles = [p for p in profiles if p.id == example_model_id]
    else:
        profiles = await _load_model_profiles(db, project_id, allow_list_ids)
        surface_options = {"raise_on_transient": True} if raise_on_transient else {}
        if model_personas:
            executor_surfaces = await load_executor_surfaces(
                [p.id for p in profiles], jwt_token, model_personas, **surface_options,
            )
        else:
            executor_surfaces = await load_executor_surfaces(
                [p.id for p in profiles], jwt_token, **surface_options,
            )
        profiles = _apply_executor_surface(profiles, executor_surfaces)
    if persona_id is not None:
        raise ValueError("Project personas are no longer supported; select a model persona for a conversation")
    return [SelectableModelInfo(
        id=p.id, display_name=p.display_name, slug=p.slug,
        overview=p.overview, surface_restricted=p.surface_restricted,
        example_questions=p.suggested_questions if example_model_id is not None else [],
    ) for p in profiles]
