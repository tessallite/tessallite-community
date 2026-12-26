"""Ranked candidates for mapping a shared dimension into another model (Lane 4).

A conformed dimension already bound in one model (the reference) is mapped into
the current model by choosing one of its dimensions. Candidates are ranked on
data evidence only: key type family, the share of sampled keys found in the other column in both directions, and the hierarchy level the key sits at.
The dimension name is returned as a hint and never affects the rank.

Distinct values are sampled through the query router's ``/introspect`` (the
modeller-only modelling surface the table preview and the path assistant use).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select

from shared.config.settings import get_settings
from shared.connector_qualify import (
    quote_literal, registered_relation_sql, safe_ident, transpile_preview_sql,
)
from shared.db.models import Dimension, HierarchyLevel, ModelColumn, ModelTable
from shared.type_family import parse_scalar_type
from shared.semantic.conformed_binding import conformed_key_kind

def sample_limit() -> int:
    """Candidate distinct keys sampled (CONFORMED_CANDIDATE_SAMPLE_LIMIT)."""
    return get_settings().CONFORMED_CANDIDATE_SAMPLE_LIMIT


def measured_candidate_limit() -> int:
    """Candidates of a matching type family whose values are sampled per request."""
    return get_settings().CONFORMED_CANDIDATE_MEASURED_LIMIT


@dataclass
class KeyColumn:
    dimension_id: UUID
    dimension_name: str
    column_id: UUID
    column_name: str
    data_type: str
    table_id: UUID
    level_ordinal: Optional[int]
    source_id: UUID | None = None
    is_primary_key: bool = False


@dataclass
class Candidate:
    key: KeyColumn
    type_match: bool
    level_match: Optional[bool]
    overlap: Optional[float] = None
    matched_values: Optional[int] = None
    sampled_values: Optional[int] = None
    name_hint: bool = False
    notes: list[str] = field(default_factory=list)


async def key_columns(db, model_id: UUID, dimension_ids: Optional[set[UUID]] = None) -> list[KeyColumn]:
    """Dimensions of a model with a physical key column, with the key's hierarchy level."""
    query = (
        select(Dimension, ModelColumn, ModelTable.source_id)
        .join(ModelColumn, ModelColumn.id == Dimension.source_column_id)
        .join(ModelTable, ModelTable.id == ModelColumn.model_table_id)
        .where(Dimension.model_id == model_id)
    )
    if dimension_ids is not None:
        query = query.where(Dimension.id.in_(dimension_ids))
    rows = (await db.execute(query)).all()
    column_ids = [column.id for _dimension, column, _source_id in rows]
    levels: dict[UUID, int] = {}
    if column_ids:
        for column_id, ordinal in (
            await db.execute(
                select(HierarchyLevel.key_attribute_id, HierarchyLevel.ordinal).where(
                    HierarchyLevel.key_attribute_source == "physical_column",
                    HierarchyLevel.key_attribute_id.in_(column_ids),
                )
            )
        ).all():
            levels[column_id] = min(ordinal, levels.get(column_id, ordinal))
    return [
        KeyColumn(
            dimension_id=dimension.id,
            dimension_name=dimension.display_name or dimension.name,
            column_id=column.id,
            column_name=column.column_name,
            data_type=column.data_type,
            table_id=column.model_table_id,
            level_ordinal=levels.get(column.id),
            source_id=source_id,
            is_primary_key=column.is_primary_key,
        )
        for dimension, column, source_id in rows
    ]


def distinct_values_sql(connector: str, physical_name: str, column_name: str) -> str:
    # Equal-count bands over distinct keys keep repeats and the low end of
    # the domain from dominating the sample. Use row positions for every
    # orderable key type, including types that do not support MIN().
    column = safe_ident(column_name)
    table = registered_relation_sql(physical_name)
    limit = sample_limit()
    canonical = (
        f"WITH distinct_keys AS (SELECT DISTINCT {column} AS v FROM {table} "
        f"WHERE {column} IS NOT NULL), "
        f"bands AS (SELECT v, NTILE({limit}) OVER (ORDER BY v) AS band FROM distinct_keys), "
        "ranked AS (SELECT v, ROW_NUMBER() OVER (PARTITION BY band ORDER BY v) AS position FROM bands) "
        f"SELECT v FROM ranked WHERE position = 1 ORDER BY v LIMIT {limit}"
    )
    return transpile_preview_sql(connector, canonical)


def membership_count_sql(
    connector: str, physical_name: str, column_name: str,
    values: list[Any], candidate_type: str,
) -> str:
    """Count sampled candidate keys present in the reference's full domain.

    Keep the candidate's declared scalar type, including numeric precision.
    EXISTS counts each candidate once even if the reference has repeated keys.
    The existing renderer owns quoting and connector translation.
    """
    scalar_type = parse_scalar_type(candidate_type)
    if scalar_type is None or not values or len(values) > sample_limit():
        raise ValueError("Cannot render a bounded typed candidate sample")
    # quote_literal is the shared string-literal owner used by the canonical
    # renderer; values remain contained, including quotes and backslashes.
    literals = [
        f"CAST({quote_literal('postgresql', str(value).lower() if isinstance(value, bool) else str(value))} "
        f"AS {scalar_type.sql(dialect='postgres')})"
        for value in values
    ]
    rows = ", ".join(f"({literal})" for literal in literals)
    column = safe_ident(column_name)
    table = registered_relation_sql(physical_name)
    canonical = (
        f"SELECT COUNT(*) AS matched FROM (VALUES {rows}) AS candidate(v) "
        f"WHERE EXISTS (SELECT 1 FROM {table} AS reference "
        f"WHERE reference.{column} = candidate.v)"
    )
    return transpile_preview_sql(connector, canonical)


def _names_alike(left: str, right: str) -> bool:
    a, b = left.casefold().replace("_", " "), right.casefold().replace("_", " ")
    return a == b or a in b or b in a


def rank(reference: KeyColumn, candidates: list[Candidate]) -> list[Candidate]:
    """Order by evidence: type, then value overlap, then hierarchy level. Never by name."""
    for candidate in candidates:
        candidate.name_hint = _names_alike(candidate.key.dimension_name, reference.dimension_name) or (
            _names_alike(candidate.key.column_name, reference.column_name)
        )
    return sorted(
        candidates,
        key=lambda c: (
            not c.type_match,
            -(c.overlap if c.overlap is not None else 0.0),
            c.overlap == 0.0,
            not bool(c.level_match),
            c.key.dimension_id,
        ),
    )


def assess(reference: KeyColumn, key: KeyColumn) -> Candidate:
    reference_kind = conformed_key_kind(reference.data_type)
    type_match = reference_kind is not None and reference_kind == conformed_key_kind(key.data_type)
    level_match = (
        None if key.level_ordinal is None or reference.level_ordinal is None
        else key.level_ordinal == reference.level_ordinal
    )
    return Candidate(key=key, type_match=type_match, level_match=level_match)


def measurement_priority(candidate: Candidate) -> tuple[bool, bool, UUID]:
    """Spend the budget on declared keys and corresponding levels first."""
    return not candidate.key.is_primary_key, not bool(candidate.level_match), candidate.key.dimension_id


def measure_overlap(
    candidate: Candidate, matched: int, sampled: int, *, bounded_sample: bool = False,
) -> None:
    candidate.sampled_values = sampled
    candidate.matched_values = matched
    candidate.overlap = matched / sampled if sampled else 0.0
    if bounded_sample:
        candidate.notes.append("sampled")

