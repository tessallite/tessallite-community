"""Excel's member-resolution probe (Bug-10150).

Every Excel cube function -- ``CUBEVALUE``, ``CUBEMEMBER``, ``CUBEKPIMEMBER`` --
sends TWO Execute statements per formula. The first fetches the value. The second
asks the server to resolve the member's identity, and Excel keeps the value it
just received only if that comes back non-null::

    WITH MEMBER [Measures].[XL_SD0] AS 'strtomember("[Measures].[x]").UniqueName'
         MEMBER [Measures].[XL_SD1] AS 'strtomember("[Measures].[x]").properties("caption")'
         MEMBER [Measures].[XL_SD2] AS
           '{strtomember("[Measures].[x]")}.item(0).item(0).level.UniqueName'
    SELECT {[Measures].[XL_SD0],[Measures].[XL_SD1],[Measures].[XL_SD2]} ON 0
    FROM [<cube>] CELL PROPERTIES VALUE

These are METADATA expressions: the value is the member's own identity, not
anything in the fact table. Without this module they fell through to the
``arithmetic`` classifier -- the bracketed measure reference inside the string
literal looks like an operand -- and every cell was written NULL. A null
UniqueName tells Excel the member does not exist, so the number it had already
received was discarded and the cell rendered ``#N/A``.

Verified against all 22 historical revisions of ``mdx_calc_members.py``: this has
never resolved, on any build, since the file was created on 2026-05-01. It is a
gap, not a regression.

Kept in its own module deliberately. ``mdx_calc_members.py`` and
``mdx_execute.py`` are the most change-sensitive files on the XMLA path; they
take only the wiring (a classifier call, an evaluator branch, one argument) while
every regex, lookup and identity rule lives here.

Two contracts this module must not break:

* A unique name ARRIVES in internal ``[Name].[Name]`` form, because
  ``xmla_server._statement_wire_to_internal`` rewrites the whole statement --
  string literals included -- before parsing. Every identity it RETURNS is in the
  WIRE form, because that is what MDSCHEMA advertised and what Excel compares
  against.
* A hidden measure is absent from MDSCHEMA_MEASURES, so it must not resolve here
  either; otherwise the probe would confirm a member the catalogue denies.

Fails closed throughout. An unknown measure, an unknown hierarchy, or a level
that cannot be identified unambiguously returns ``None`` rather than a plausible
guess -- a wrong identity would bind an Excel formula to the wrong member.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, NamedTuple
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as ET
from shared.typed_member_ref import encode_member_key_token

from .kpi_member_functions import measure_address, measure_member_reference
from .member_uname import (
    AmbiguousMemberKeyPath,
    CalculatedGroupKey,
    FlatMemberLevels,
    LegacyMemberIndex,
    UnresolvedMemberKeyPath,
    is_unshared_flat_name,
    level_name_from_uname,
    member_key_path_identity,
    member_key_reference,
    member_uname_typed_key_mask,
    parse_member_uname,
    qualify_member_uname,
    synthetic_all_member_uname,
)
from .ts_mdx_parser import (
    MdxNode,
    ParsedMDX,
    decode_mdx_string,
    parse_mdx_calc_expression,
    parse_mdx_expression,
)

logger = logging.getLogger(__name__)

# MDSCHEMA property names Excel asks for, mapped to our internal property kind.
_PROPERTY_BY_NAME: dict[str, str] = {
    "CAPTION": "caption",
    "MEMBER_CAPTION": "caption",
    "NAME": "name",
    "MEMBER_NAME": "name",
    "UNIQUENAME": "uname",
    "MEMBER_UNIQUE_NAME": "uname",
    "LEVEL_UNIQUE_NAME": "level_uname",
    "LEVEL_NAME": "level_name",
    "HIERARCHY_UNIQUE_NAME": "hierarchy_uname",
}

def _split_property(expr: str) -> tuple[str, str]:
    """Split ``<member expr>.<property>`` into ``(head, property_kind)``.

    Returns ``("", "")`` when the expression does not end in a member property
    this server can answer -- including a ``.Properties("...")`` call naming a
    property we do not publish, which must stay unresolved rather than be
    answered with a guess.
    """
    parsed = parse_mdx_expression(expr or "")
    if parsed.has_error or len(parsed.nodes) != 1:
        # The general statement-expression grammar treats a direct dotted
        # method call as a reference followed by a parenthesised group. The
        # calculated-body grammar owns dotted-reference calls and returns the
        # same access node shape used by StrToMember(...).Properties(...).
        calc_node = parse_mdx_calc_expression(expr or "")
        if calc_node is None:
            return "", ""
        node = calc_node
    else:
        node = parsed.nodes[0]
    if node.kind == "ref":
        segments = node.segments
        if len(segments) < 3 or segments[-1].kind != "ident":
            return "", ""
        member = segments[-1].text.casefold()
        kind = {"name": "name", "caption": "caption", "uniquename": "uname"}.get(member)
        if not kind:
            return "", ""
        head_index = len(segments) - 1
        if head_index >= 2 and segments[-2].kind == "ident":
            qualifier = segments[-2].text.casefold()
            qualified_kind = {
                ("level", "name"): "level_name",
                ("level", "uniquename"): "level_uname",
                ("hierarchy", "name"): "hierarchy_name",
                ("hierarchy", "uniquename"): "hierarchy_uname",
            }.get((qualifier, member))
            if qualified_kind:
                head_index -= 1
                kind = qualified_kind
        head_end = segments[head_index - 1].end
        return expr[:head_end].strip(), kind
    if node.kind != "access" or not node.items:
        return "", ""

    member = node.name.casefold()
    value = node.items[0]
    if member == "properties":
        if len(node.items) != 2:
            return "", ""
        property_name = _string_literal_value(node.items[1])
        if property_name is None and node.items[1].kind == "name":
            property_name = node.items[1].name or node.items[1].text
        if property_name is None:
            return "", ""
        kind = _PROPERTY_BY_NAME.get(
            property_name.strip().upper().replace(" ", "_")
        )
        return (value.text, kind) if kind else ("", "")

    kind = {"name": "name", "caption": "caption", "uniquename": "uname"}.get(member)
    if not kind:
        return "", ""
    if value.kind == "access" and value.name.casefold() in {"level", "hierarchy"}:
        if len(value.items) != 1:
            return "", ""
        qualified_kind = {
            ("level", "name"): "level_name",
            ("level", "uniquename"): "level_uname",
            ("hierarchy", "name"): "hierarchy_name",
            ("hierarchy", "uniquename"): "hierarchy_uname",
        }.get((value.name.casefold(), member))
        return (value.items[0].text, qualified_kind) if qualified_kind else ("", "")
    return value.text, kind


def _string_literal_value(node: MdxNode) -> str | None:
    """Return the body of one parsed quoted literal, or ``None`` otherwise."""
    if node.kind != "string":
        return None
    text = node.text.strip()
    if len(text) < 2 or text[0] not in "\"'" or text[-1] != text[0]:
        return None
    return decode_mdx_string(text)


def _head_member_uname(head: str) -> str:
    """Reduce a probe's member expression to the member unique name it names.

    Handles the two shapes Excel emits -- ``StrToMember("<uname>")`` and the
    set/tuple form ``{StrToMember("<uname>")}.Item(0).Item(0)`` -- plus a bare
    unique name. Anything else returns ``""`` (unresolvable).
    """
    parsed = parse_mdx_expression(head or "")
    if parsed.has_error or len(parsed.nodes) != 1:
        return ""

    def unwrap(node: MdxNode, depth: int = 0) -> str:
        if depth > 12:
            return ""
        if node.kind == "access" and node.name.casefold() == "item":
            if len(node.items) != 2 or node.items[1].text.strip() != "0":
                return ""
            return unwrap(node.items[0], depth + 1)
        if node.kind in {"set", "group"}:
            if len(node.items) != 1:
                return ""
            return unwrap(node.items[0], depth + 1)
        if node.kind == "call" and node.name.casefold() in {"strtomember", "strtotuple"}:
            args = node.args()
            if not args or len(args[0]) != 1:
                return ""
            if len(args) > 2 or (len(args) == 2 and (
                len(args[1]) != 1 or args[1][0].name.casefold() != "constrained"
            )):
                return ""
            literal = _string_literal_value(args[0][0])
            if literal is None:
                return ""
            nested = parse_mdx_expression(literal)
            if not nested.has_error and len(nested.nodes) == 1:
                resolved = unwrap(nested.nodes[0], depth + 1)
                if resolved:
                    return resolved
            # A literal caption is looked up in the catalogue. A malformed
            # qualified address must never be interpreted as a caption.
            if node.name.casefold() == "strtomember" and not literal.lstrip().startswith("["):
                return literal.strip()
            return ""
        if node.kind == "ref" and len(node.segments) >= 2 and all(
            segment.kind in {"name", "key"} for segment in node.segments
        ):
            return node.text.strip()
        return ""

    return unwrap(parsed.nodes[0])


def classify_member_metadata(expr: str) -> tuple[str, str] | None:
    """Return the address or caption and property for a member-metadata expression.

    ``None`` means "not a member-metadata expression", and the caller's remaining
    classifiers run exactly as before. Deliberately narrow: it claims only an
    expression that both ends in a member property this server publishes AND
    reduces to a single literal lookup target.
    """
    head, prop = _split_property(expr)
    if not prop:
        return None
    uname = _head_member_uname(head)
    if not uname:
        return None
    return uname, prop


def member_metadata_probe_targets(
    declared_members: dict[str, str],
    axis_measure_refs: list[str],
) -> list[str]:
    """Return lookup targets when the statement only probes member metadata.

    *declared_members* maps each ``WITH MEMBER [Measures].[X]`` name to its
    expression; *axis_measure_refs* are the measures the axes reference. The
    statement qualifies when every declared member is a member-metadata
    expression and the axes reference nothing but those members. The caller
    can answer it without projecting any model measures.

    The caller must still check there is no slicer, subselect or dimension on
    an axis; this function only judges the calculated members.
    """
    declared = {name.casefold() for name in declared_members}
    if not declared or not axis_measure_refs or any(ref.casefold() not in declared for ref in axis_measure_refs):
        return []
    targets = []
    for expr in declared_members.values():
        # Accept either a parsed WITH MEMBER expression or the older caller's
        # `AS <body>` text, but identify both wrappers from parser nodes.
        source = expr or ""
        parsed = parse_mdx_expression(source)
        if parsed.has_error or not parsed.nodes:
            return []
        nodes = list(parsed.nodes)
        if nodes[0].kind == "name" and nodes[0].name.casefold() == "as":
            nodes = nodes[1:]
        if not nodes:
            return []
        if len(nodes) == 1 and nodes[0].kind == "string":
            text = _string_literal_value(nodes[0])
            if text is None:
                return []
        else:
            text = source[nodes[0].start:nodes[-1].end].strip()
        member = classify_member_metadata(text)
        if member is None:
            return []
        targets.append(member[0])
    return targets


def apply_member_metadata(
    column: str,
    member_uname: str,
    prop: str,
    rows: list[dict[str, Any]],
    resolver: Callable[[str, str], Any] | None,
) -> None:
    """Write a member's resolved identity into *column* on every row.

    The value is the member's own identity, so it is constant across rows. When
    the statement produced no rows at all (a metadata-only probe need not touch
    the fact table) one carrier row is created so the response has a cell to put
    the answer in -- without it the axis would advertise the members and every
    cell would come back nil, which is the failure this module exists to fix.
    """
    value: Any = None
    if resolver is not None:
        try:
            value = resolver(member_uname, prop)
        except Exception as exc:
            # Never fault the whole statement over a metadata lookup: NULL here is
            # a truthful "unresolved", which the client renders as #N/A.
            logger.warning(
                "Bug-10150: member-metadata resolver raised for member %r "
                "property %r: %s", member_uname, prop, exc,
            )
            value = None

    if value is None:
        logger.info(
            "Bug-10150: member %r has no %r in this catalogue; returning NULL.",
            member_uname, prop,
        )

    if not rows:
        rows.append({})
    for row in rows:
        row[column] = value


_DATASET_NS = {"md": "urn:schemas-microsoft-com:xml-analysis:mddataset"}
_AXIS_MEMBERS = ".//md:Axis[@name='Axis0']//md:Member"


def member_domain_from_clause(parsed: ParsedMDX) -> str:
    """Use the same cube without prefiltering the member domain by a selection."""
    cube = parsed
    while cube.subselect is not None:
        cube = cube.subselect
    start, end = cube.from_clause_span
    if start < 0:
        raise ValueError("The statement has no cube for member resolution.")
    return parsed.raw_mdx[start:end]


async def _load_member_level(hierarchy, level, from_clause, execute):
    level_ref = f"{hierarchy}.[{level.replace(']', ']]')}]" if level is not None else hierarchy
    return await _load_member_domain(
        [f"{level_ref}.Members"], level, from_clause, execute, hierarchy=hierarchy,
    )


async def _load_member_domain(expressions, level, from_clause, execute, *, hierarchy):
    members = await _load_member_axis(expressions, from_clause, execute)
    return _member_domain(members, level, hierarchy)


class IncompleteMemberRead(ValueError):
    """A member read returned fewer members than the statement names."""


async def _load_member_axis(expressions, from_clause, execute, *, properties=""):
    """The members of the listed set expressions, read together.

    A read over the result limit is split in half: members that fit the limit
    in separate reads are never refused because they were asked for together.
    """
    try:
        body = await execute(f"SELECT {{{', '.join(expressions)}}}{properties} ON 0 {from_clause}")
    except IncompleteMemberRead:
        if len(expressions) == 1:
            raise
        middle = len(expressions) // 2
        return [
            member for half in (expressions[:middle], expressions[middle:])
            for member in await _load_member_axis(half, from_clause, execute, properties=properties)
        ]
    return ET.fromstring(body).findall(_AXIS_MEMBERS, _DATASET_NS)


def _member_domain(members: Iterable[Element], level: str | None, hierarchy: str):
    domain = {}
    for member in members:
        uname = member.findtext("md:UName", "", _DATASET_NS)
        member_hierarchy, uname_level, kind, path = parse_member_uname(uname)
        if member_hierarchy.casefold() != hierarchy.casefold():
            continue
        member_level = level_name_from_uname(
            member.findtext("md:LName", "", _DATASET_NS), member_hierarchy,
        )
        if (
            kind in {"key", "caption"}
            and not any(isinstance(part, CalculatedGroupKey) for part in path)
            and member_level
            and (level is None or member_level.casefold() == level.casefold())
            and (uname_level is None or member_level.casefold() == uname_level.casefold())
        ):
            domain[member_key_path_identity(path)] = (
                tuple(path), member.findtext("md:Caption", None, _DATASET_NS),
            )
    return domain


def _member_coordinate(hierarchy: str, level: str | None, keys: Sequence[Any]) -> str:
    if level is not None:
        return qualify_member_uname(hierarchy, level, list(keys))
    return member_key_reference(hierarchy, [keys[0]])


class WrittenMember(NamedTuple):
    """One member reference of a statement, as ``MemberPathResolver`` reads it."""

    hierarchy: str
    levels: tuple[str | None, ...]
    keys: tuple[Any, ...]
    typed: tuple[bool, ...]
    caption: str | None = None


class MemberPathResolver:
    """Verify full coordinates and resolve ambiguous spellings among visible siblings.

    A caller with several members gives them all to ``prime`` first: the number
    of reads then follows the hierarchy levels named, never the members.
    """

    def __init__(self, from_clause: str, execute: Callable[[str], Awaitable[str]]):
        self._from_clause = from_clause
        self._execute = execute
        self._siblings = {}
        self._flat_names: dict[str, dict[str, bool]] = {}
        self._coordinates: dict[tuple, bool] = {}

    async def prime(self, members: Iterable[WrittenMember], *, verify: bool = True) -> None:
        """Read everything ``resolve`` needs for these members together.

        A member that cannot be resolved is left for ``resolve`` to report.
        """
        members = list(members)
        names: dict[str, list[str]] = {}
        for member in members:
            if member.caption is not None and member.levels == (None,):
                names.setdefault(member.hierarchy, []).append(member.caption)
        for hierarchy, spellings in names.items():
            await self.prime_flat_names(hierarchy, spellings)

        paths = [(member, list(member.keys)) for member in members if member.caption is None]
        for depth in range(max((len(path) for _, path in paths), default=0)):
            unresolved = [
                (m, path) for m, path in paths if depth < len(path) and not m.typed[depth]
            ]
            parents: dict[tuple, list[tuple]] = {}
            for member, path in unresolved:
                if member.levels[depth] is not None:
                    parents.setdefault((
                        member.hierarchy, member.levels[depth],
                        member.levels[depth - 1] if depth else None,
                    ), []).append(tuple(path[:depth]))
            for (hierarchy, level, parent_level), parent_paths in parents.items():
                await self._read_children(hierarchy, level, parent_level, parent_paths)
            failed = set()
            for member, path in unresolved:
                try:
                    path[depth] = await self._sibling_key(member, depth, path)
                except (UnresolvedMemberKeyPath, AmbiguousMemberKeyPath):
                    failed.add(id(path))
            paths = [(m, path) for m, path in paths if id(path) not in failed]
        if verify:
            await self._read_coordinates(
                (m.hierarchy, m.levels[-1], path) for m, path in paths if m.typed[-1]
            )

    async def _sibling_key(self, member: WrittenMember, depth: int, path: Sequence[Any]) -> Any:
        """The key a legacy spelling denotes among the children of its parent."""
        index, domain = await self._load_siblings(
            member.hierarchy, member.levels[depth],
            member.levels[depth - 1] if depth else None, path[:depth],
        )
        return domain[index.resolve_key(member.keys[depth])][0][-1]

    @staticmethod
    def _coordinate_id(hierarchy: str, level: str | None, path: Sequence[Any]) -> tuple:
        return hierarchy.casefold(), (level or "").casefold(), member_key_path_identity(path)

    async def _read_coordinates(
        self, coordinates: Iterable[tuple[str, str | None, Sequence[Any]]],
    ) -> None:
        """Record which full coordinates exist, with one read for each level."""
        pending: dict[tuple[str, str | None], dict[tuple, Sequence[Any]]] = {}
        for hierarchy, level, path in coordinates:
            identity = self._coordinate_id(hierarchy, level, path)
            if identity not in self._coordinates:
                pending.setdefault((hierarchy, level), {})[identity] = path
        for (hierarchy, level), paths in pending.items():
            lookup = [_member_coordinate(hierarchy, level, path) for path in paths.values()]
            domain = _member_domain(
                await _load_member_axis(lookup, self._from_clause, self._execute), level, hierarchy,
            )
            for identity, path in paths.items():
                self._coordinates[identity] = member_key_path_identity(path) in domain

    async def prime_flat_names(self, hierarchy: str, spellings: Iterable[Any]) -> None:
        """Look up flat published text names as text keys, all in one read.

        ``[Hier].[Berlin]`` is the published name of the member whose text key
        is ``Berlin``, so it resolves without enumerating the level, however
        large it is, and the names of one set share one read. Spellings a
        non-text key can share are left to the sibling domain.
        """
        found = self._flat_names.setdefault(hierarchy.casefold(), {})
        pending = sorted({s for s in spellings if is_unshared_flat_name(s) and s not in found})
        if not pending:
            return
        lookup = [
            f"{hierarchy}.&[{encode_member_key_token(s, force_typed=True)}]" for s in pending
        ]
        domain = _member_domain(
            await _load_member_axis(lookup, self._from_clause, self._execute), None, hierarchy,
        )
        for spelling in pending:
            found[spelling] = member_key_path_identity([spelling]) in domain

    async def resolve(self, member: WrittenMember, *, verify: bool = True) -> tuple[Any, ...]:
        """The complete typed coordinate of one member.

        ``verify=False`` leaves the existence of an already typed coordinate to
        the caller, who reads it in another context.
        """
        await self.prime([member], verify=verify)
        hierarchy, levels, keys, typed, caption = member
        if caption is not None:
            return tuple(await self._resolve_caption(hierarchy, levels, caption))
        resolved = list(keys)
        for depth in range(len(resolved)):
            if not typed[depth]:
                resolved[depth] = await self._sibling_key(member, depth, resolved)
        if verify and typed[-1] and not self._coordinates[self._coordinate_id(hierarchy, levels[-1], resolved)]:
            raise UnresolvedMemberKeyPath("A member key could not be resolved.")
        return tuple(resolved)

    async def _resolve_caption(self, hierarchy: str, levels: Sequence[str | None], caption: str):
        if tuple(levels) == (None,):
            # A flat published name is its member's text key, ahead of any
            # other member's caption.
            await self.prime_flat_names(hierarchy, [caption])
            if self._flat_names[hierarchy.casefold()].get(caption):
                return [caption]
        index, domain = await self._load_siblings(
            hierarchy, levels[-1], level_depth=len(levels) if len(levels) > 1 else None,
        )
        return domain[index.resolve_caption(caption, prefer_text_key=True)][0]

    async def _load_siblings(
        self, hierarchy: str, level: str | None,
        parent_level: str | None = None, parent_path: Sequence[Any] = (),
        *, level_depth: int | None = None,
    ):
        level_id = self._sibling_id(hierarchy, level, parent_path, level_depth)
        if level_id not in self._siblings:
            if level is not None and level_depth is None:
                await self._read_children(hierarchy, level, parent_level, [parent_path])
            else:
                domain = await _load_member_level(
                    hierarchy, level, self._from_clause, self._execute,
                )
                self._siblings[level_id] = self._sibling_index(
                    domain, level_depth or 1, flat=level is None,
                ), domain
        return self._siblings[level_id]

    @staticmethod
    def _sibling_id(
        hierarchy: str, level: str | None, parent_path: Sequence[Any], level_depth: int | None = None,
    ) -> tuple:
        return (
            hierarchy.casefold(), (level or "").casefold(), member_key_path_identity(parent_path), level_depth,
        )

    @staticmethod
    def _sibling_index(domain, depth: int, *, flat: bool = False) -> LegacyMemberIndex:
        index = LegacyMemberIndex()
        for identity, (path, caption) in domain.items():
            if len(path) == depth:
                index.add(identity, path[-1], caption, flat=flat)
        return index

    async def _read_children(
        self, hierarchy: str, level: str, parent_level: str | None,
        parent_paths: Iterable[Sequence[Any]],
    ) -> None:
        """Read the children of every parent not read yet, together.

        All.Children selects the root even when the first level also names a
        flat attribute. Deeper reads stay under their resolved parents so
        unrelated branches cannot fill the cap.
        """
        pending = {
            level_id: tuple(path) for path in parent_paths
            if (level_id := self._sibling_id(hierarchy, level, path)) not in self._siblings
        }
        if not pending:
            return
        domain = await _load_member_domain(
            [
                (_member_coordinate(hierarchy, parent_level, path) if path
                 else synthetic_all_member_uname(hierarchy)) + ".Children"
                for path in pending.values()
            ],
            level, self._from_clause, self._execute, hierarchy=hierarchy,
        )
        children: dict[tuple, dict] = {}
        for identity, (path, caption) in domain.items():
            children.setdefault(member_key_path_identity(path[:-1]), {})[identity] = path, caption
        for level_id, parent_path in pending.items():
            own = children.get(member_key_path_identity(parent_path), {})
            self._siblings[level_id] = self._sibling_index(own, len(parent_path) + 1), own


async def load_member_metadata(
    references: Iterable[str],
    from_clause: str,
    execute: Callable[[str], Awaitable[str]],
    *,
    cube_from_clause: str,
    hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]],
    flat_levels: FlatMemberLevels,
) -> dict[str, dict[str, str]]:
    """Verify data members through the governed MDX axis path.

    Resolve ambiguous legacy prefixes against the caller's complete sibling
    domain, then read properties by full coordinate in the statement context.
    """
    ns = _DATASET_NS
    paths = MemberPathResolver(cube_from_clause, execute)
    written: dict[str, tuple[WrittenMember, str | None, tuple[str, ...]]] = {}
    for reference in dict.fromkeys(references):
        hierarchy, level, grammar, keys = parse_member_uname(reference)
        if grammar not in {"key", "caption"}:
            continue
        wire, levels = hierarchy_levels.get(hierarchy.casefold(), (hierarchy, (None,)))
        flat_qualifiers = flat_levels.get(hierarchy.casefold(), ())
        if len(levels) == 1:
            levels = (None,)  # Use the published hierarchy with the flat lookup grammar.
        if len(keys) > len(levels):
            continue
        expected_level = levels[len(keys) - 1]
        if level is not None and expected_level is not None and level.casefold() != expected_level.casefold():
            continue
        if level is not None and flat_qualifiers and level.casefold() not in flat_qualifiers:
            continue
        member = WrittenMember(
            wire, tuple(levels[:len(keys)]), tuple(keys),
            member_uname_typed_key_mask(reference) or (False,) * len(keys),
            keys[0] if grammar == "caption" else None,
        )
        written[reference] = member, level or expected_level, flat_qualifiers
    await paths.prime((member for member, _, _ in written.values()), verify=False)
    coordinates: dict[str, tuple[Any, ...]] = {}
    for reference, (member, _, _) in written.items():
        try:
            coordinates[reference] = await paths.resolve(member, verify=False)
        except UnresolvedMemberKeyPath:
            continue

    # The properties are read in the statement context, one read for each level.
    lookups: dict[tuple[str, str | None], dict[str, None]] = {}
    for reference, keys in coordinates.items():
        member, lookup_level, _ = written[reference]
        lookups.setdefault((member.hierarchy, lookup_level), {})[
            _member_coordinate(member.hierarchy, lookup_level, keys)
        ] = None
    found: dict[tuple, list[Element]] = {}
    for (wire, lookup_level), names in lookups.items():
        for element in await _load_member_axis(
            list(names), from_clause, execute, properties=" DIMENSION PROPERTIES MEMBER_NAME",
        ):
            path = parse_member_uname(element.findtext("md:UName", "", ns))[3]
            found.setdefault((wire, lookup_level, member_key_path_identity(path)), []).append(element)

    result = {}
    for reference, keys in coordinates.items():
        member, lookup_level, flat_qualifiers = written[reference]
        wire = member.hierarchy
        matches = found.get((wire, lookup_level, member_key_path_identity(keys)), [])
        if len(matches) != 1:
            continue
        element = matches[0]
        name = element.findtext("md:MEMBER_NAME", None, ns)
        level_uname = element.findtext("md:LName", "", ns)
        returned_level = level_name_from_uname(level_uname, wire)
        if (
            name is None or not returned_level
            or (lookup_level is not None and lookup_level.casefold() != returned_level.casefold())
            or (flat_qualifiers and returned_level.casefold() not in flat_qualifiers)
        ):
            continue
        result[reference] = {
            "uname": element.findtext("md:UName", "", ns),
            "caption": element.findtext("md:Caption", "", ns),
            "name": name,
            "level_uname": level_uname,
            "lookup": _member_coordinate(wire, lookup_level, keys),
        }
    return result


def build_member_metadata_resolver(
    measures_meta: list[dict[str, Any]] | None,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
    *,
    include_hidden_measures: bool = False,
    member_name_to_wire: Callable[[str], str] | None = None,
    verified_members: dict[str, dict[str, str]] | None = None,
) -> Callable[[str, str], Any]:
    """Resolve identities from the scoped catalogue and verified member axes.

    Returns a callable taking ``(member_unique_name, property_kind)`` where
    ``property_kind`` is one of ``uname`` / ``name`` / ``caption`` /
    ``level_uname`` / ``level_name`` / ``hierarchy_uname`` / ``hierarchy_name``,
    and giving back the string this server publishes for that member in MDSCHEMA
    -- or ``None`` when the member is not in this persona's catalogue. Hidden
    measures remain excluded unless the caller is serving an authorized
    technical catalogue that advertised them through Discover.

    Every identity string is taken from the SAME producer the DISCOVER rowsets
    use, so the probe can never answer with a name Excel did not already cache.
    """
    from src.dax.cube_model import (
        build_cube_dimensions,
        hierarchy_unique_name_for,
        internal_hierarchy_unique_name_for,
    )
    from src.dax.member_uname import (
        MEASURES_LEVEL_UNIQUE_NAME,
        member_filter_matches,
        synthetic_all_member_metadata,
    )

    measures_by_name: dict[str, dict[str, Any]] = {}
    measures_by_caption: dict[str, list[dict[str, Any]]] = {}
    for measure in (measures_meta or []):
        name = measure_address(measure)
        if name:
            measures_by_name.setdefault(name.casefold(), measure)
            caption = str(measure.get("display_name") or measure["name"]).strip()
            measures_by_caption.setdefault(caption.casefold(), []).append(measure)

    # Indexed under BOTH brackets: internal is what arrives, but a caller working
    # in wire form (or a client that skipped the rewrite) resolves too.
    dims_by_hierarchy: dict[str, dict[str, Any]] = {}
    for dim in build_cube_dimensions(
        list(dimensions_meta or []), list(hierarchy_defs or []),
    ):
        for bracket in (
            internal_hierarchy_unique_name_for(dim),
            hierarchy_unique_name_for(dim),
        ):
            dims_by_hierarchy.setdefault(bracket.casefold(), dim)

    def _resolve_measure(measure: dict[str, Any] | None, prop: str) -> Any:
        if measure is None:
            return None
        name = str(measure.get("name") or "")
        if prop == "uname":
            return measure_member_reference(measure_address(measure))
        if prop == "name":
            return name
        if prop == "caption":
            # Same expression MDSCHEMA_MEASURES uses for MEASURE_CAPTION.
            return str(measure.get("display_name") or name)
        # The Measures dimension is one flat level. These strings are exactly the
        # ones mdschema publishes for it, so Excel matches what it already cached.
        # Bug-10154: the LEVEL is ``[Measures].[MeasuresLevel]`` as in SSAS -- the
        # bare ``[Measures]`` is the hierarchy, and answering it for the level
        # left Excel's CUBE functions unable to place the member.
        if prop == "level_uname":
            return MEASURES_LEVEL_UNIQUE_NAME
        if prop == "hierarchy_uname":
            return "[Measures]"
        if prop == "level_name":
            return "MeasuresLevel"
        if prop == "hierarchy_name":
            return "Measures"
        return None

    def _resolve_dimension_member(
        uname: str,
        hier_bracket: str,
        grammar: str,
        keys: list[Any],
        prop: str,
    ) -> Any:
        dimension = dims_by_hierarchy.get(hier_bracket.casefold())
        if dimension is None:
            return None
        wire_hierarchy = hierarchy_unique_name_for(dimension)
        dim_name = str(dimension.get("name") or "")
        model_name = dimension.get("model_hierarchy_name", dim_name)

        if grammar == "all":
            all_member = synthetic_all_member_metadata(wire_hierarchy, model_name)
            metadata = {**all_member, "level_uname": all_member["lname"], "level_name": "(All)"}
        else:
            returned = (verified_members or {}).get(uname)
            if returned is None:
                return None
            hierarchy, _, returned_grammar, path = parse_member_uname(returned["uname"])
            level = level_name_from_uname(returned["level_uname"], hierarchy)
            if returned_grammar not in {"key", "caption"} or not level or len(keys) != len(path):
                return None
            wire_reference = f"{wire_hierarchy}{uname[len(hier_bracket):]}"
            if not member_filter_matches(
                returned.get("lookup", wire_reference), candidate_hier_bracket=hierarchy,
                candidate_level_name=level, candidate_key_path=path,
            ):
                return None
            metadata = {**returned, "level_name": level}

        if prop == "hierarchy_uname":
            return wire_hierarchy
        if prop == "hierarchy_name":
            return model_name
        return metadata.get(prop)

    def resolve(uname: str, prop: str) -> Any:
        hier_bracket, _, grammar, keys = parse_member_uname(uname)
        if grammar == "invalid":
            candidates = measures_by_caption.get(uname.casefold(), [])
            value = (
                _resolve_measure(candidates[0], prop)
                if len(candidates) == 1 and candidates[0].get("xmla_support_measure") else None
            )
        elif grammar == "measure":
            value = _resolve_measure(measures_by_name.get(keys[0].casefold()), prop) if keys else None
        else:
            value = _resolve_dimension_member(
                uname.strip(), hier_bracket, grammar, keys, prop,
            )
        if (member_name_to_wire is not None and isinstance(value, str)
                and prop in {"uname", "level_uname", "hierarchy_uname"}):
            return member_name_to_wire(value)
        return value

    return resolve
