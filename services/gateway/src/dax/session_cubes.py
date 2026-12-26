"""Excel grouping views over the session's governed source cube (Bug-10927).

Only the client's definition is retained. Every use binds it again over the
current persona's served metadata; stored state grants no field access and
contains no data. Group values belong to the existing calculated-member and
query-router owners, not to this protocol view.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from dataclasses import asdict, dataclass
from typing import Any

from shared.config.bootstrap import system_snapshot_get

from src.dax import session_store
from src.dax.cube_model import (
    dimension_unique_name_for, hierarchy_unique_name_for,
    internal_hierarchy_unique_name_for, model_field_name_from_reference,
)
from src.dax.kpi_member_functions import measure_address
from src.dax.session_cube_names import reserve_grouping_names
from src.dax.ts_mdx_parser import SessionCubeStatement, parse_mdx_expression

_STATE_KEY = "session_cubes"
_BASE_SCHEMA_KEY = "session_cube_base_schema"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"


def reference_parts(written: str) -> tuple[tuple[str, str], ...]:
    parsed = parse_mdx_expression(written)
    if parsed.has_error or len(parsed.nodes) != 1:
        raise ValueError(f"The session-cube reference {written} could not be read.")
    node = parsed.nodes[0]
    if node.kind == "name":
        return (("name", node.name),)
    if node.kind != "ref" or not node.segments:
        raise ValueError(f"The session-cube reference {written} must name an object.")
    return tuple((segment.kind, segment.text) for segment in node.segments)


def _identity(written: str) -> tuple[tuple[str, str], ...]:
    return tuple((kind, name.casefold()) for kind, name in reference_parts(written))


def object_name(written: str) -> str:
    parts = reference_parts(written)
    if len(parts) != 1 or parts[0][0] not in {"name", "ident"}:
        raise ValueError(f"The session-cube name {written} must be one object name.")
    return parts[0][1]


def _source_reference(written: str, source_cube: str) -> tuple[tuple[str, str], ...]:
    parts = reference_parts(written)
    if len(parts) < 2 or parts[0][1].casefold() != source_cube.casefold():
        raise ValueError(f"{written} must belong to the declared source cube.")
    return tuple((kind, text.casefold()) for kind, text in parts[1:])


def missing_source_field_names(
    definition: SessionCubeStatement,
    measures: list[dict[str, Any]],
    cube_dimensions: list[dict[str, Any]],
) -> set[str]:
    """Collect unresolved source fields for the governed lookup."""
    if len(definition.sources) != 1:
        raise ValueError("An Excel grouping view must have one governed source cube.")
    source_cube = object_name(definition.sources[0]).casefold()
    dimension_references = _dimension_references(cube_dimensions)
    flat_names = {
        dimension["name"].casefold() for dimension in cube_dimensions
        if dimension.get("source") != "hierarchy"
    }
    measure_names = {measure_address(measure).casefold() for measure in measures}
    names = set()
    for parameter in definition.parameters:
        if parameter["kind"] == "dimension" and parameter["from"]:
            continue
        parts = _source_reference(parameter["source"], source_cube)
        name = model_field_name_from_reference(tuple(name for _, name in parts)).casefold()
        if parameter["kind"] == "measure":
            if name not in measure_names:
                names.add(name)
        elif parts not in dimension_references and name not in flat_names:
            names.add(name)
    return names


def _bracket(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


@dataclass
class BoundSessionCube:
    name: str
    measures: list[dict[str, Any]]
    dimensions: list[dict[str, Any]]
    derived_dimensions: list[dict[str, Any]]


def _dimension_references(cube_dimensions: list[dict[str, Any]]) -> dict[tuple, list[dict[str, Any]]]:
    wire: dict[tuple, list[dict[str, Any]]] = {}
    legacy: dict[tuple, list[dict[str, Any]]] = {}
    for dimension in cube_dimensions:
        for identity in {
            _identity(dimension_unique_name_for(dimension)),
            _identity(hierarchy_unique_name_for(dimension)),
        }:
            wire.setdefault(identity, []).append(dimension)
        identity = _identity(internal_hierarchy_unique_name_for(dimension))
        # A legacy spelling without a namespace addressed the hierarchy
        # when the flat field and hierarchy shared a model name.
        if dimension.get("source") == "hierarchy" or identity not in legacy:
            legacy[identity] = [dimension]
    # An exact wire identity takes precedence over the ungrouped fallback.
    return legacy | wire


def bind_definition(
    definition: SessionCubeStatement,
    measures: list[dict[str, Any]],
    cube_dimensions: list[dict[str, Any]],
) -> BoundSessionCube:
    """Resolve written objects on an already persona-bound cube surface.

    This is reference binding, not a visibility policy: callers supply only
    metadata admitted by the existing model/field-surface owners. Rebinding a
    definition after a field is removed fails rather than reusing old grants.
    """
    name = object_name(definition.name)
    if len(definition.sources) != 1:
        raise ValueError("An Excel grouping view must have one governed source cube.")
    source_name = object_name(definition.sources[0])
    if name.casefold() == source_name.casefold():
        raise ValueError("A private grouping view cannot have the name of its source catalogue. Choose another name.")
    for parameter in definition.parameters:
        if parameter["kind"] != "dimension":
            continue
        for part in parameter["content"]:
            if part["kind"] == "default_member":
                if reference_parts(part["expression"])[-1][1] not in {"(All)", "All"}:
                    raise ValueError("A grouping view currently requires the All default member.")
            elif not parameter["from"] and part["kind"] in {"level", "group"}:
                raise ValueError("Source level changes must be declared in the grouped hierarchy, not silently applied to its source.")
    sources: dict[str, list[dict[str, Any]]] = {}
    projected_measures: list[dict[str, Any]] = []
    projected_dimensions: list[dict[str, Any]] = []
    derived: list[dict[str, Any]] = []
    measure_names: set[str] = set()
    hierarchy_names: set[tuple] = set()
    dimension_references = _dimension_references(cube_dimensions)

    # Bind source objects first: a derived dimension may precede its hidden
    # source in the command without changing its association.
    for parameter in definition.parameters:
        if parameter["kind"] == "measure":
            target = _source_reference(parameter["source"], source_name)
            matches = [
                measure for measure in measures
                if target in {
                    (("name", measure_address(measure).casefold()),),
                    (("name", "measures"), ("name", measure_address(measure).casefold())),
                }
            ]
            if len(matches) != 1 or matches[0].get("calculated_expression"):
                raise ValueError(f"The source measure {parameter['source']} is unavailable.")
            alias = object_name(parameter["alias"]) if parameter["alias"] else matches[0]["name"]
            if alias.casefold() in measure_names:
                raise ValueError(f"The session-cube measure {alias} is declared twice.")
            measure_names.add(alias.casefold())
            projected = {
                **copy.deepcopy(matches[0]), "name": alias,
                "session_source_name": matches[0]["name"],
                "is_hidden": bool(parameter["hidden"] or matches[0].get("is_hidden")),
            }
            projected.pop("xmla_measure_address", None)  # The private cube has its own namespace.
            projected_measures.append(projected)
            continue
        if parameter["from"]:
            continue
        if parameter["not_related"]:
            raise ValueError("A derived dimension must declare its source with FROM.")
        target = _source_reference(parameter["source"], source_name)
        matches = dimension_references.get(target, [])
        if not matches:
            raise ValueError(f"The source dimension {parameter['source']} is unavailable.")
        source_member_hierarchies = {
            _identity(hierarchy_unique_name_for(item)) for item in matches
        } | {
            _identity(internal_hierarchy_unique_name_for(item)) for item in matches
        }
        for part in parameter["content"]:
            if part["kind"] == "member" and _identity(part["name"])[:2] not in source_member_hierarchies:
                raise ValueError("A source slice must select members of its included source hierarchy.")
        alias = object_name(parameter["alias"]) if parameter["alias"] else ""
        source_key = alias.casefold() if alias else parameter["source"].casefold()
        if source_key in sources:
            raise ValueError(f"The source dimension {parameter['source']} is declared twice.")
        sources[source_key] = matches
        for dimension in matches:
            item = copy.deepcopy(dimension)
            item["session_source_name"] = dimension["name"]
            item["session_definition"] = copy.deepcopy(parameter)
            if alias:
                original = reference_parts(hierarchy_unique_name_for(dimension))
                # An alias on a hierarchy changes that hierarchy's name; an
                # alias on a dimension changes its owning dimension only.
                if len(target) == 2:
                    item["name"] = alias
                    item["display_name"] = alias
                    item["xmla_dimension_unique_name"] = _bracket(original[0][1])
                    item["xmla_hierarchy_unique_name"] = _bracket(original[0][1]) + "." + _bracket(alias)
                else:
                    item["xmla_dimension_unique_name"] = _bracket(alias)
                    item["xmla_hierarchy_unique_name"] = _bracket(alias) + "." + _bracket(original[-1][1])
            item["is_hidden"] = bool(parameter["hidden"] or dimension.get("is_hidden"))
            identity = _identity(hierarchy_unique_name_for(item))
            if identity in hierarchy_names:
                raise ValueError("A hierarchy is declared twice in the session cube.")
            hierarchy_names.add(identity)
            projected_dimensions.append(item)

    for parameter in definition.parameters:
        if parameter["kind"] != "dimension" or not parameter["from"]:
            continue
        source_key = object_name(parameter["from"]).casefold()
        originals = sources.get(source_key) or []
        if len(originals) != 1:
            raise ValueError("A grouped hierarchy must name one included source hierarchy.")
        original = originals[0]
        target = reference_parts(parameter["alias"] or parameter["source"])
        if len(target) != 2 or any(kind != "name" for kind, _ in target):
            raise ValueError("A grouped hierarchy must name its dimension and hierarchy.")
        item = copy.deepcopy(original)
        item.update({
            "name": target[-1][1], "display_name": target[-1][1],
            "session_source_name": original["name"],
            "xmla_dimension_unique_name": _bracket(target[0][1]),
            "xmla_hierarchy_unique_name": ".".join(_bracket(text) for _, text in target),
            "is_hidden": bool(parameter["hidden"] or original.get("is_hidden")),
            "session_definition": copy.deepcopy(parameter),
            "session_source_dimension": copy.deepcopy(original),
        })
        identity = _identity(hierarchy_unique_name_for(item))
        if identity in hierarchy_names:
            raise ValueError("A hierarchy is declared twice in the session cube.")
        hierarchy_names.add(identity)
        levels = [part for part in parameter["content"] if part["kind"] == "level"]
        level_names = [object_name(level["alias"] or level["name"]) for level in levels]
        if not levels or len({level.casefold() for level in level_names}) != len(level_names):
            raise ValueError("A grouped hierarchy needs distinct declared levels.")
        grouped_levels = {
            object_name(level["name"]).casefold() for level in levels if level["grouping"]
        }
        source_identities = {
            _identity(hierarchy_unique_name_for(original)),
            _identity(internal_hierarchy_unique_name_for(original)),
        }
        groups: set[tuple] = set()

        def check_content(content: list[dict[str, Any]]) -> None:
            for part in content:
                if part["kind"] == "group":
                    path = reference_parts(part["name"])
                    if (len(path) != 2 or any(kind != "name" for kind, _ in path)
                            or path[0][1].casefold() not in grouped_levels):
                        raise ValueError("A group must belong to a declared grouping level.")
                    key = _identity(part["name"])
                    if key in groups:
                        raise ValueError("A grouping member is declared twice.")
                    groups.add(key)
                    check_content(part["content"])
                elif part["kind"] == "member":
                    path = _identity(part["name"])
                    if len(path) < 3 or path[:2] not in source_identities:
                        raise ValueError("A grouped member must belong to its source hierarchy.")

        check_content(parameter["content"])
        item["levels"] = [
            {"name": level_name, "ordinal": index, "session_grouping": level["grouping"]}
            for index, (level_name, level) in enumerate(zip(level_names, levels))
            if object_name(level["name"]) != "(All)"
        ]
        item["source"] = "hierarchy"
        derived.append(item)
        projected_dimensions.append(item)
    reserve_grouping_names(projected_dimensions)
    return BoundSessionCube(name, projected_measures, projected_dimensions, derived)


async def remember(
    session_id: str, catalog: str, definition: SessionCubeStatement,
) -> None:
    """Keep only the original definition; EndSession deletes it with the token."""
    limit = int(system_snapshot_get("gateway.xmla_session_private_view_limit"))
    # A view must read newer than the base date a previous view left behind,
    # or the client keeps the base metadata for the new view.
    created = datetime.now(timezone.utc).replace(microsecond=0)
    base_date = await base_schema_date(session_id, catalog)
    if base_date:
        created = max(created, _parse(base_date) + timedelta(seconds=1))
    try:
        admitted = await session_store.set_state_entry(
            session_id, _STATE_KEY,
            json.dumps([catalog.casefold(), object_name(definition.name).casefold()]),
            # SSAS dates a session cube's schema at its CREATE; a client reloads
            # the view's metadata when that date is newer than its cache.
            {"catalog": catalog, "definition": asdict(definition),
             "created": created.strftime(_DATE_FORMAT)},
            max_entries=limit,
        )
    except OverflowError:
        raise ValueError(
            f"This connection has reached its private view limit of {limit}. "
            "Remove an existing grouping or replace a view before creating another."
        ) from None
    if not admitted:
        raise ValueError("A grouping cube requires a live XMLA session. Reconnect and try again.")


async def forget(session_id: str, catalog: str, name: str) -> bool:
    """Drop one private view; False when the session has no view of that name.

    Excel drops its view before it creates the next one, for example to add a
    second group to the same field (Bug-11501).
    """
    return await session_store.delete_state_entry(
        session_id, _STATE_KEY,
        json.dumps([catalog.casefold(), object_name(name).casefold()]),
    )


async def definitions(session_id: str, catalog: str) -> dict[str, dict[str, Any]]:
    if not await session_store.contains(session_id):
        return {}
    stored = await session_store.get_state(session_id, _STATE_KEY) or {}
    return {
        object_name(item["definition"]["name"]).casefold(): item
        for item in stored.values() if item["catalog"].casefold() == catalog.casefold()
    }


async def schema_dates(session_id: str, catalog: str) -> dict[str, str]:
    """When each private view of the session was created, by view name."""
    return {
        object_name(item["definition"]["name"]): item["created"]
        for item in (await definitions(session_id, catalog)).values() if item.get("created")
    }


async def lookup(
    session_id: str, catalog: str, name: str,
) -> tuple[str, SessionCubeStatement] | None:
    stored = (await definitions(session_id, catalog)).get(name.casefold())
    if stored is None:
        return None
    data = stored["definition"]
    return stored["catalog"], SessionCubeStatement(
        data["name"], tuple(data["sources"]), tuple(data["parameters"]),
    )


def _parse(value: str) -> datetime:
    return datetime.strptime(value, _DATE_FORMAT).replace(tzinfo=timezone.utc)


async def mark_served(session_id: str, catalog: str, name: str) -> None:
    """Date the base cube's schema just after a view the client has used.

    The client caches one schema date per PivotCache. Once it has read a view,
    that date is the view's CREATE time; at Ungroup it reloads the base cube's
    metadata only if the base reads newer (Bug-10927). The date is fixed, so
    the client reloads once, not on every request.
    """
    created = (await schema_dates(session_id, catalog)).get(name)
    if not created:
        return
    after = (_parse(created) + timedelta(seconds=1)).strftime(_DATE_FORMAT)
    current = await base_schema_date(session_id, catalog)
    if current is None or current < after:
        await session_store.set_state_entry(
            session_id, _BASE_SCHEMA_KEY, catalog.casefold(), after,
        )


async def base_schema_date(session_id: str, catalog: str) -> str | None:
    """The base cube's schema date in this session, once a view has been used."""
    stored = await session_store.get_state(session_id, _BASE_SCHEMA_KEY) or {}
    return stored.get(catalog.casefold())
