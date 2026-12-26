"""Shared hierarchy-level dimension resolution and member captions.

Two entry points:
1. ``load_hierarchy_level_dimensions`` — ORM-based (async, needs DB session).
   Used by the query-router binder.
2. ``resolve_hierarchy_dimension_map`` — dict-based (sync, no DB).
   Used by the XMLA gateway which fetches metadata over HTTP.

Both share the same core resolution logic so hierarchy-level→dimension
mapping stays consistent across the binder and the gateway. Effective member
captions share one Python and canonical-SQL definition for source grouping
and protocol rendering.
"""
from __future__ import annotations

import types
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import HierarchyDefinition, HierarchyLevel


BLANK_MEMBER = "(blank)"
# Python's str.isspace/strip characters, shared with canonical SQL TRIM.
MEMBER_CAPTION_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def effective_member_caption(value: Any, key: Any) -> str:
    """A declared display value, with empty captions falling back to the key."""
    if value is not None and str(value).strip(MEMBER_CAPTION_WHITESPACE):
        return str(value)
    return BLANK_MEMBER if key is None or str(key) == "" else str(key)


def effective_member_caption_sql(
    caption: str, key: str, *, caption_data_type: str | None = None,
    key_data_type: str | None = None,
) -> str:
    """The same caption at source grouping, in canonical PostgreSQL."""
    from shared.type_family import parse_scalar_type
    from sqlglot import exp

    from shared.semantic.sql_nodes import fragment, render

    def text(expression: str, data_type: str | None) -> exp.Expression:
        # Python's Boolean caption is True/False. Backend text casts have
        # different spellings, so use the declared type before grouping.
        declared = parse_scalar_type(data_type)
        if declared is not None and declared.this in {exp.DataType.Type.BOOLEAN, exp.DataType.Type.BIT}:
            return exp.Case(ifs=[
                exp.If(this=exp.Is(this=fragment(expression), expression=exp.Boolean(this=truth)),
                       true=exp.Literal.string(str(truth)))
                for truth in (True, False)
            ])
        return exp.Cast(this=fragment(expression), to=exp.DataType.build("TEXT"))

    caption_text = text(caption, caption_data_type)
    trimmed = exp.Trim(
        this=caption_text, expression=exp.Literal.string(MEMBER_CAPTION_WHITESPACE), position="BOTH",
    )
    key_or_blank = exp.Coalesce(
        this=exp.Nullif(this=text(key, key_data_type), expression=exp.Literal.string("")),
        expressions=[exp.Literal.string(BLANK_MEMBER)],
    )
    return render(exp.Case(
        ifs=[exp.If(
            this=exp.Is(this=exp.Nullif(this=trimmed, expression=exp.Literal.string("")), expression=exp.Null()),
            true=key_or_blank,
        )],
        default=caption_text.copy(),
    ))


async def load_hierarchy_level_dimensions(
    model_id: object,
    db: AsyncSession,
) -> list[types.SimpleNamespace]:
    """Load hierarchy levels as virtual dimensions for query-time resolution.

    Returns a list of ``SimpleNamespace`` objects with all fields the
    semantic binder needs: id, name, source_column_id,
    user_defined_attribute_id, hierarchy_id/name, level ordinal, and
    dimension_kind / is_time_dim derived from the parent hierarchy.
    """
    result = await db.execute(
        select(HierarchyDefinition, HierarchyLevel)
        .join(HierarchyLevel, HierarchyLevel.hierarchy_id == HierarchyDefinition.id)
        .where(HierarchyDefinition.model_id == model_id)
        .order_by(HierarchyDefinition.name, HierarchyLevel.ordinal)
    )
    hierarchy_rows: dict[str, dict[str, Any]] = {}
    for hierarchy, level in result.all():
        row = hierarchy_rows.setdefault(str(hierarchy.id), {
            "id": hierarchy.id,
            "name": hierarchy.name,
            "dimension_kind": hierarchy.dimension_kind,
            "levels": [],
        })
        row["levels"].append({
            "id": level.id,
            "name": level.name,
            "key_attribute_source": level.key_attribute_source,
            "key_attribute_id": level.key_attribute_id,
            "ordinal": level.ordinal,
        })
    return hierarchy_level_dimensions_from_snapshot(list(hierarchy_rows.values()))


def hierarchy_level_dimensions_from_snapshot(
    hierarchy_rows: list[dict[str, Any]],
) -> list[types.SimpleNamespace]:
    """Resolve the aggregate grain vocabulary from pinned hierarchy rows."""
    raw: list[types.SimpleNamespace] = []
    bare_count: dict[str, int] = {}
    ordered_hierarchies = sorted(
        hierarchy_rows,
        key=lambda row: (str(row.get("name") or ""), str(row.get("id") or "")),
    )
    for hierarchy in ordered_hierarchies:
        hierarchy_name = str(hierarchy.get("name") or "")
        ordered_levels = sorted(
            hierarchy.get("levels") or [],
            key=lambda row: (
                row.get("ordinal") if isinstance(row.get("ordinal"), int) else 2**31,
                str(row.get("id") or ""),
            ),
        )
        for level in ordered_levels:
            level_name = str(level.get("name") or "").strip()
            if not level_name:
                continue
            source = str(level.get("key_attribute_source") or "").strip()
            if source == "physical_column":
                source_column_id = level.get("key_attribute_id")
                uda_id = None
            elif source == "user_defined_attribute":
                source_column_id = None
                uda_id = level.get("key_attribute_id")
            else:
                continue
            qualified = f"{hierarchy_name}.{level_name}"
            raw.append(types.SimpleNamespace(
                id=f"hlevel-{level.get('id')}",
                name=qualified,
                bare_name=level_name,
                source_column_id=source_column_id,
                user_defined_attribute_id=uda_id,
                hierarchy_id=hierarchy.get("id"),
                hierarchy_name=hierarchy_name,
                hierarchy_level_id=level.get("id"),
                hierarchy_level_ordinal=level.get("ordinal"),
                is_hierarchy_level=True,
                dimension_kind=hierarchy.get("dimension_kind"),
                is_time_dim=(hierarchy.get("dimension_kind") == "time"),
            ))
            bare_count[level_name] = bare_count.get(level_name, 0) + 1

    out: list[types.SimpleNamespace] = []
    seen_qualified: set[str] = set()
    for dim in raw:
        if dim.name in seen_qualified:
            continue
        seen_qualified.add(dim.name)
        out.append(dim)
        if bare_count.get(dim.bare_name, 0) == 1 and dim.bare_name not in seen_qualified:
            alias = types.SimpleNamespace(**vars(dim))
            alias.name = dim.bare_name
            out.append(alias)
            seen_qualified.add(dim.bare_name)
    return out


async def load_dimensions_with_hierarchy_levels(
    model_id: object,
    db: AsyncSession,
    dimensions: list[Any],
) -> list[Any]:
    """Return the canonical grain vocabulary used by aggregate builders.

    Explicit dimensions retain precedence over hierarchy aliases with the same
    name. Qualified hierarchy names remain available, while an unambiguous bare
    level alias is included when it does not collide with an explicit dimension.
    """
    combined = list(dimensions)
    names_seen = {dimension.name for dimension in combined}
    for hierarchy_level in await load_hierarchy_level_dimensions(model_id, db):
        if hierarchy_level.name in names_seen:
            continue
        combined.append(
            types.SimpleNamespace(
                id=hierarchy_level.id,
                name=hierarchy_level.name,
                source_column_id=hierarchy_level.source_column_id,
                user_defined_attribute_id=hierarchy_level.user_defined_attribute_id,
                is_time_dim=hierarchy_level.is_time_dim,
            )
        )
        names_seen.add(hierarchy_level.name)
    return combined


async def resolve_aggregate_layout_with_hierarchy_levels(
    model_id: object,
    db: AsyncSession,
    dimensions: list[Any],
    resolver: Any = None,
    **layout_kwargs: Any,
) -> tuple[Any, list[Any]]:
    """Resolve a refresh layout with the creator's hierarchy vocabulary.

    Flat dimensions remain the fast path. Only an unknown grain dimension
    triggers the hierarchy query and retry; unknown measures and every other
    resolution error remain fail-closed without changing their meaning.
    """
    from shared.semantic.grain_resolver import (
        GrainResolutionError,
        resolve_aggregate_layout,
    )
    resolve = resolver or resolve_aggregate_layout

    try:
        return (
            resolve(dimensions=dimensions, **layout_kwargs),
            dimensions,
        )
    except GrainResolutionError as exc:
        if not str(exc).startswith("Unknown dimension:"):
            raise
        combined = await load_dimensions_with_hierarchy_levels(
            model_id, db, dimensions
        )
        return (
            resolve(dimensions=combined, **layout_kwargs),
            combined,
        )


def resolve_hierarchy_dimension_map(
    dimensions_meta: list[dict[str, Any]],
    hierarchy_meta: list[dict[str, Any]],
) -> tuple[set[str], dict[str, dict[str, str]], dict[str, str]]:
    """Build hierarchy→dimension mapping from raw metadata dicts.

    Used by the XMLA gateway which fetches model metadata over HTTP.
    A hierarchy may carry an XMLA lookup alias in ``name`` and its original
    SQL qualifier in ``model_hierarchy_name``.

    Returns:
        dim_names: set of all known dimension names (including virtual
            hierarchy-level names that have no explicit Dimension object).
        hierarchy_level_dim_map: ``{hierarchy_name_lower: {level_name_lower: dim_name}}``.
        hierarchy_default_dim_map: ``{hierarchy_name_lower: dim_name}``
            for the deepest (leaf) level of each hierarchy.
    """
    dim_names: set[str] = set()
    dim_by_source: dict[tuple[str, str], str] = {}
    dim_by_id: dict[str, str] = {}

    for d in dimensions_meta:
        dim_name = str(d.get("name") or "").strip()
        if not dim_name:
            continue
        dim_names.add(dim_name)
        if d.get("id"):
            dim_by_id[str(d["id"])] = dim_name
        source_col_id = d.get("source_column_id")
        if source_col_id:
            dim_by_source[("physical_column", str(source_col_id))] = dim_name
        uda_id = d.get("user_defined_attribute_id")
        if uda_id:
            dim_by_source[("user_defined_attribute", str(uda_id))] = dim_name

    hierarchy_level_dim_map: dict[str, dict[str, str]] = {}
    hierarchy_default_dim_map: dict[str, str] = {}
    bare_count: dict[str, int] = {}
    virtual_entries: list[tuple[str, str, str, str]] = []

    for h in hierarchy_meta:
        hname = str(h.get("name") or "").strip()
        if not hname:
            continue
        hkey = hname.lower()
        model_name = h.get("model_hierarchy_name", hname)
        levels = sorted(
            h.get("levels") or [],
            key=lambda item: int(item.get("ordinal", 0)),
        )

        by_level: dict[str, str] = {}
        for lvl in levels:
            lname = str(lvl.get("name") or "").strip()
            if not lname:
                continue

            key_attr = lvl.get("key_attribute") or {}
            source = str(
                key_attr.get("source")
                or lvl.get("key_attribute_source")
                or "physical_column"
            ).strip()
            attr_id = key_attr.get("id") or lvl.get("key_attribute_id")
            source_key = (source, str(attr_id)) if attr_id else None

            logical_keys = lvl.get("key_dimension_ids")
            if logical_keys is None:
                dim_name = dim_by_source.get(source_key) if source_key else None
            else:
                dim_name = next((dim_by_id[str(key)] for key in logical_keys if str(key) in dim_by_id), None)
            if dim_name:
                by_level[lname.lower()] = dim_name
                continue
            # Bug-10628: a level whose key id matches no dimension is a virtual
            # level dimension; it is never mapped to a same-NAMED dimension.

            qualified = f"{model_name}.{lname}"
            dim_names.add(qualified)
            by_level[lname.lower()] = qualified
            bare_count[lname] = bare_count.get(lname, 0) + 1
            virtual_entries.append((hkey, lname.lower(), lname, qualified))

        if by_level:
            hierarchy_level_dim_map[hkey] = by_level

        default_dim = None
        for lvl in reversed(levels):
            lname = str(lvl.get("name") or "").strip().lower()
            if lname in by_level:
                default_dim = by_level[lname]
                break
        if not default_dim and hname in dim_names:
            default_dim = hname
        if default_dim:
            hierarchy_default_dim_map[hkey] = default_dim

    for _hkey, _lkey, bare_name, _qualified in virtual_entries:
        if bare_count.get(bare_name, 0) == 1 and bare_name not in dim_names:
            dim_names.add(bare_name)
            by_level = hierarchy_level_dim_map.get(_hkey)
            if by_level and by_level.get(_lkey) == _qualified:
                by_level[_lkey] = bare_name
            if hierarchy_default_dim_map.get(_hkey) == _qualified:
                hierarchy_default_dim_map[_hkey] = bare_name

    return dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map


__all__ = [
    "load_dimensions_with_hierarchy_levels",
    "load_hierarchy_level_dimensions",
    "hierarchy_level_dimensions_from_snapshot",
    "resolve_aggregate_layout_with_hierarchy_levels",
    "resolve_hierarchy_dimension_map",
]
