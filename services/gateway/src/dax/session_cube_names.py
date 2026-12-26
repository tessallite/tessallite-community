"""The names and metadata Excel's private grouping view carries, as SSAS gives them.

Excel builds a grouped PivotTable field from the session cube's metadata and
saves that description in the workbook. It relies on the shape Analysis
Services gives a grouped hierarchy (reference: the MSOLAP engine's answer to
the same CREATE SESSION CUBE, work/excel-grouping-evidence/):

- the grouped hierarchy is a user hierarchy whose levels name their attribute
  hierarchies, backed by two hidden hierarchies: the source as
  ``<source level> Internal`` and each grouping level;
- a group member is ``[H].[level].[GROUPMEMBER.[group].<parent>]`` and the
  members outside every group are one ``[H].[level].[OTHERMEMBER.<parent>]``
  per parent, the bracket body escaped as one name; a source member keeps its
  own unique name.

Inside the gateway the view's members keep their canonical key-path names
(``[H].[level].&[group]&[key]``), so every parser and query path is unchanged.
This module translates at the protocol edge only: names in Discover rows and
Execute responses go out in the SSAS form, and names a client sends back are
read into the canonical form. No value, binding or query changes here.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from html import unescape as xml_unescape
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from src.dax.cube_model import dimension_unique_name_for, hierarchy_unique_name_for
from src.dax.member_uname import (
    canonical_member_uname,
    member_key_identity,
    escape_member_key,
    parse_member_uname,
    qualify_member_uname,
    unescape_member_key,
)
from src.dax.ts_mdx_parser import statement_expression_nodes

_BODY = r"(?:[^\]]|\]\])*"
_TOKEN_RE = re.compile(rf"\[({_BODY})\]")
_RESPONSE_NAME_RE = re.compile(
    r"<(UName|PARENT_UNIQUE_NAME|MEMBER_UNIQUE_NAME)>(.*?)</\1>", re.DOTALL,
)
_MEMBER_RE = re.compile(r"(<Member Hierarchy=\"[^\"]*\">)(.*?)(</Member>)", re.DOTALL)
_SCHEMA_DATE_RE = re.compile(r"(<LastSchemaUpdate[^>]*>)[^<]*(</LastSchemaUpdate>)")
_GROUP = "GROUPMEMBER."
_OTHER = "OTHERMEMBER."


def _tokens(name: str) -> list[str] | None:
    """The unescaped bodies of ``[a].[b].[c]``; None for any other shape."""
    out, position = [], 0
    while True:
        match = _TOKEN_RE.match(name, position)
        if match is None:
            return None
        out.append(unescape_member_key(match.group(1)))
        position = match.end()
        if position == len(name):
            return out
        if name[position] != ".":
            return None
        position += 1


def _bracket(text: str) -> str:
    return f"[{escape_member_key(text)}]"


class _GroupedHierarchy:
    """One grouped hierarchy of a view: its levels and its source's grammar."""

    def __init__(self, query: Any, grouping: dict) -> None:
        self.query = query
        self.grouping = grouping
        dimension = grouping["dimension"]
        self.hierarchy = hierarchy_unique_name_for(dimension)
        self.tokens = _tokens(self.hierarchy) or []
        self.levels = [(str(level["name"]), bool(level.get("session_grouping")))
                       for level in dimension.get("levels") or []]
        self.source_multi = sum(1 for _name, grouping_level in self.levels if not grouping_level) > 1
        self.all_member = f"{self.hierarchy}.[All]"

    def level_index(self, level: Any) -> int | None:
        if not isinstance(level, str):
            return None
        for index, (name, _grouping_level) in enumerate(self.levels):
            if name.casefold() == level.casefold():
                return index
        return None

    def is_level_name(self, text: Any) -> bool:
        return isinstance(text, str) and (
            self.level_index(text) is not None or text.casefold() in {"(all)", "all"}
        )

    # -- canonical -> SSAS ---------------------------------------------------
    def wire(self, index: int, path: list[str]) -> str:
        name, grouping_level = self.levels[index]
        if not grouping_level:
            keys = [path[i] for i in range(index + 1) if not self.levels[i][1]]
            if not self.source_multi and self.level_index(keys[-1]) is not None:
                # A caption-form key here would be read as a level on echo.
                return qualify_member_uname(self.hierarchy, name, keys)
            return canonical_member_uname(self.hierarchy, name, keys, is_multi_level=self.source_multi)
        parent = self.all_member if index == 0 else self.wire(index - 1, path[:-1])
        value = path[-1]
        if value.casefold() == self.query.other_caption.casefold():
            body = _OTHER + parent
        else:
            body = f"{_GROUP}{_bracket(value)}.{parent}"
        return f"{self.hierarchy}.{_bracket(name)}.{_bracket(body)}"

    # -- SSAS -> canonical ---------------------------------------------------
    def canonical_group(self, name: str) -> str | None:
        tokens = _tokens(name)
        if tokens is None or len(tokens) != len(self.tokens) + 2 or tokens[:len(self.tokens)] != self.tokens:
            return None
        level, body = tokens[-2], tokens[-1]
        index = self.level_index(level)
        if index is None or not self.levels[index][1]:
            return None
        if body.startswith(_OTHER):
            value, parent = self.query.other_caption, body[len(_OTHER):]
        elif body.startswith(_GROUP):
            match = _TOKEN_RE.match(body, len(_GROUP))
            if match is None or body[match.end():match.end() + 1] != ".":
                return None
            value, parent = unescape_member_key(match.group(1)), body[match.end() + 1:]
        else:
            return None
        if parent.casefold() == self.all_member.casefold():
            if index != 0:
                return None
            parent_path: list[str] = []
        else:
            canonical_parent = self.canonical(parent)
            _hier, parent_level, grammar, parent_path = parse_member_uname(canonical_parent)
            if grammar != "key" or self.level_index(parent_level) != index - 1:
                return None
        return qualify_member_uname(self.hierarchy, self.levels[index][0], [*parent_path, value])

    def canonical_source(self, name: str) -> str | None:
        hier, level, grammar, keys = parse_member_uname(name)
        if hier != self.hierarchy or grammar not in {"key", "caption"} or not keys:
            return None
        if grammar == "caption" and self.is_level_name(keys[-1]):
            return None  # a level reference such as [H].[country_code1]
        index = self.level_index(level)
        if index is not None:
            if len(keys) == index + 1:
                return None  # already the canonical key path
            source_levels = [i for i in range(index + 1) if not self.levels[i][1]]
            if self.levels[index][1] or len(keys) != len(source_levels):
                return None
        elif level is not None:
            return None
        values = self.query.level_values(self.grouping, tuple(keys), partial=True)
        if not values or self.levels[len(values) - 1][1]:
            return None
        # These are source keys, not labels. Keep their declared scalar types
        # so echoed names preserve the Discover identity and distinguish NULL,
        # empty text, and numeric text.
        return qualify_member_uname(
            self.hierarchy, self.levels[len(values) - 1][0], values,
        )

    def canonical(self, name: str) -> str:
        return self.canonical_group(name) or self.canonical_source(name) or name

    def child_count(self, name: str) -> int | None:
        """How many members a grouping member holds, from the view's population;
        None when the name is not a grouping member or no population was read."""
        hier, level, grammar, path = parse_member_uname(name)
        index = self.level_index(level)
        if hier != self.hierarchy or grammar != "key" or index is None or not self.levels[index][1]:
            return None
        population = self.query.populations.get(self.grouping["dimension"]["name"])
        if population is None or index + 1 >= len(self.levels):
            return None
        columns = self.grouping["level_columns"]

        def path_of(item: dict, depth: int) -> tuple[Any, ...]:
            return tuple(member_key_identity(item["values"][c]) for c in columns[:depth])

        parent_path = tuple(member_key_identity(value) for value in path)
        return len({
            path_of(item, index + 2)
            for item in population
            if path_of(item, index + 1) == parent_path
        })


class GroupingNames:
    """Translate one view's member names between the canonical and SSAS forms."""

    def __init__(self, query: Any, *, schema_date: str | None = None) -> None:
        self.hierarchies = [_GroupedHierarchy(query, grouping) for grouping in query.groupings.values()]
        self.schema_date = schema_date

    def _owner(self, name: str) -> _GroupedHierarchy | None:
        for hierarchy in self.hierarchies:
            if name.startswith(hierarchy.hierarchy + "."):
                return hierarchy
        return None

    def to_wire(self, name: str) -> str:
        owner = self._owner(name) if name else None
        if owner is None:
            return name
        hier, level, grammar, path = parse_member_uname(name)
        index = owner.level_index(level)
        if hier != owner.hierarchy or grammar != "key" or index is None or len(path) != index + 1:
            return name
        return owner.wire(index, path)

    def to_canonical(self, name: str) -> str:
        owner = self._owner(name) if name else None
        return owner.canonical(name) if owner is not None else name

    def statement(self, text: str) -> str:
        """Read the SSAS names in a client's MDX as the canonical names."""
        if not self.hierarchies or "[" not in text:
            return text
        edits = []
        nodes = (child for root in statement_expression_nodes(text) or () for child in root.walk())
        for node in nodes:
            end = node.start
            for segment in node.segments:
                if segment.kind == "ident":
                    break  # keep member properties such as .Children intact
                end = segment.end
            if end == node.start:
                continue
            name = text[node.start:end]
            canonical = self.to_canonical(name)
            if canonical != name:
                edits.append((node.start, end, canonical))
        for start, end, canonical in sorted(edits, reverse=True):
            text = text[:start] + canonical + text[end:]
        return text

    def _children(self, match: re.Match) -> str:
        """A grouping member's real child count, as SSAS gives it, whether or not
        the children are in this answer (DisplayInfo low word and the property)."""
        inner = match.group(2)
        found = re.search(r"<UName>(.*?)</UName>", inner, re.DOTALL)
        if found is None:
            return match.group(0)
        name = xml_unescape(found.group(1))
        owner = self._owner(name)
        count = owner.child_count(name) if owner is not None else None
        if count is None:
            return match.group(0)

        def display(info: re.Match) -> str:
            old = int(info.group(1))
            flags = old & ~0xFFFF if old > 1 else 0
            return f"<DisplayInfo>{flags | min(count, 0xFFFF)}</DisplayInfo>"

        inner = re.sub(r"<DisplayInfo>(\d+)</DisplayInfo>", display, inner)
        inner = re.sub(r"<CHILDREN_CARDINALITY>\d+</CHILDREN_CARDINALITY>",
                       f"<CHILDREN_CARDINALITY>{count}</CHILDREN_CARDINALITY>", inner)
        return match.group(1) + inner + match.group(3)

    def response(self, body: str) -> str:
        """Write the canonical member names of an Execute response in SSAS form,
        with the view's own schema date in its CubeInfo."""
        body = _MEMBER_RE.sub(self._children, body)
        if self.schema_date:
            body = _SCHEMA_DATE_RE.sub(lambda m: f"{m.group(1)}{self.schema_date}{m.group(2)}", body, count=1)

        return rewrite_response_member_names(body, self.to_wire)

    def restrictions(self, restrictions: dict[str, list[str]]) -> dict[str, list[str]]:
        return {
            key: ([self.to_canonical(value) for value in values]
                  if key.upper() == "MEMBER_UNIQUE_NAME" else values)
            for key, values in restrictions.items()
        }

    def member_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for row in rows:
            for column in ("MEMBER_UNIQUE_NAME", "PARENT_UNIQUE_NAME"):
                if row.get(column):
                    row[column] = self.to_wire(str(row[column]))
        return rows


def rewrite_response_member_names(body: str, to_wire: Callable[[str], str]) -> str:
    """Apply a protocol address to member identity elements at serialization."""
    def rewrite(match: re.Match) -> str:
        value = xml_unescape(match.group(2))
        wire = to_wire(value)
        if wire == value:
            return match.group(0)
        return f"<{match.group(1)}>{xml_escape(wire)}</{match.group(1)}>"

    return _RESPONSE_NAME_RE.sub(rewrite, body)


def _attribute_hierarchy(level: str, grouping_level: bool) -> str:
    return level if grouping_level else f"{level} Internal"


def reserve_grouping_names(dimensions: list[dict]) -> None:
    """Allocate backing names across the whole bound view, before publication."""
    taken = {hierarchy_unique_name_for(dimension).casefold() for dimension in dimensions}
    for dimension in dimensions:
        if not dimension.get("session_source_dimension"):
            continue
        owner = dimension_unique_name_for(dimension)
        if _tokens(owner) is None:
            raise ValueError("A grouped hierarchy must have a valid XMLA dimension name.")
        # Keep the source attributes before grouping attributes, as SSAS lists them.
        levels = sorted(dimension.get("levels") or [], key=lambda level: bool(level.get("session_grouping")))
        for level in levels:
            preferred = _attribute_hierarchy(str(level["name"]), bool(level.get("session_grouping")))
            name, suffix = preferred, 1
            while f"{owner}.{_bracket(name)}".casefold() in taken:
                suffix += 1
                name = f"{preferred} {suffix}"
            taken.add(f"{owner}.{_bracket(name)}".casefold())
            level["session_attribute_hierarchy_name"] = name


def _hidden_hierarchies(dimension: dict) -> list[tuple[str, str, str, str]]:
    """(source level, allocated name, origin, structure) behind a grouped one."""
    levels = sorted(dimension.get("levels") or [], key=lambda level: bool(level.get("session_grouping")))
    return [(str(level["name"]), level["session_attribute_hierarchy_name"],
             "2" if level.get("session_grouping") else "6",
             "1" if level.get("session_grouping") else "0") for level in levels]


def grouping_rows(rtype: str, rows: list[dict[str, Any]], dimensions: list[dict],
                  names: GroupingNames | None = None) -> list[dict[str, Any]]:
    """Give a private view's Discover rows the shape SSAS gives a grouped hierarchy."""
    grouped = [d for d in dimensions if d.get("session_source_dimension")]
    if not grouped:
        return rows
    if rtype == "MDSCHEMA_MEMBERS" and names is not None:
        return names.member_rows(rows)
    if rtype not in {"MDSCHEMA_HIERARCHIES", "MDSCHEMA_LEVELS"}:
        return rows
    out = list(rows)
    for dimension in grouped:
        hierarchy = hierarchy_unique_name_for(dimension)
        owner = dimension_unique_name_for(dimension)
        hidden = [(source, name, origin, structure, f"{owner}.{_bracket(name)}")
                  for source, name, origin, structure in _hidden_hierarchies(dimension)]
        own = [row for row in out if row.get("HIERARCHY_UNIQUE_NAME") == hierarchy]
        if not own:
            continue
        added: list[dict[str, Any]] = []
        if rtype == "MDSCHEMA_HIERARCHIES":
            row = own[0]
            row.update(HIERARCHY_ORIGIN="1", STRUCTURE="1")
            ordinal = max(int(r.get("HIERARCHY_ORDINAL") or 0) for r in out)
            for offset, (_source, name, origin, structure, unique) in enumerate(hidden, start=1):
                copy = {key: value for key, value in row.items() if key != "HIERARCHY_GUID"}
                copy.update(
                    HIERARCHY_NAME=name, HIERARCHY_UNIQUE_NAME=unique, HIERARCHY_CAPTION=name,
                    DEFAULT_MEMBER=f"{unique}.[All]", ALL_MEMBER=f"{unique}.[All]",
                    HIERARCHY_IS_VISIBLE="false", HIERARCHY_ORIGIN=origin, STRUCTURE=structure,
                    HIERARCHY_ORDINAL=str(ordinal + offset),
                )
                added.append(copy)
        else:
            levels = {str(level["name"]).casefold(): level["session_attribute_hierarchy_name"]
                      for level in dimension.get("levels") or []}
            all_row = next((row for row in own if str(row.get("LEVEL_NUMBER")) == "0"), None)
            for row in own:
                row.update(LEVEL_ORIGIN="1", LEVEL_UNIQUE_SETTINGS="0")
                if str(row.get("LEVEL_NUMBER")) == "0":
                    row["LEVEL_IS_VISIBLE"] = "true"  # SSAS shows a grouped hierarchy's All level
                level = str(row.get("LEVEL_NAME", ""))
                if str(row.get("LEVEL_NUMBER")) != "0" and level.casefold() in levels:
                    row["LEVEL_ATTRIBUTE_HIERARCHY_NAME"] = levels[level.casefold()]
            for source_level, name, origin, _structure, unique in hidden:
                data = next((row for row in own
                             if str(row.get("LEVEL_NAME", "")).casefold() == source_level.casefold()), None)
                for template, level, number in ((all_row, "(All)", "0"), (data, name, "1")):
                    if template is None:
                        continue
                    copy = {key: value for key, value in template.items() if key != "LEVEL_GUID"}
                    copy.update(
                        HIERARCHY_UNIQUE_NAME=unique, LEVEL_NAME=level, LEVEL_CAPTION=level,
                        LEVEL_UNIQUE_NAME=f"{unique}.{_bracket(level)}", LEVEL_NUMBER=number,
                        LEVEL_IS_VISIBLE="false", LEVEL_ORIGIN=origin, LEVEL_UNIQUE_SETTINGS="0",
                    )
                    if number == "1":
                        copy["LEVEL_ATTRIBUTE_HIERARCHY_NAME"] = level
                    else:
                        copy.pop("LEVEL_ATTRIBUTE_HIERARCHY_NAME", None)
                    added.append(copy)
        position = out.index(own[-1]) + 1
        out[position:position] = added
    return out
