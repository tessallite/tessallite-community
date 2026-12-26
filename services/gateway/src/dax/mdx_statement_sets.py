"""A statement's own named sets, and the members that belong to them (Bug-10937).

An MDX statement may declare sets of its own (``WITH SET <name> AS <set>``) and
refer to them by name in later sets, in calculated members and on the axes.
Excel draws a slicer with one such statement::

    WITH SET __XLSlice0 AS { [Measures].[<measure>] }
         SET __XLExistingMembers AS NonEmpty(<level>.members, __XLSlice0)
         SET __XLExistingRangeMembers AS SubSet(__XLExistingMembers, 0, 1000)
         SET __XLNonExistingRangeMembers AS
           Iif(__XLExistingRangeMembers.Count = 1000, {},
               SubSet(Except(<level>.members, __XLExistingMembers), ..., 1000))
         MEMBER [Measures].[__XLRelated] AS
           Intersect(<hierarchy>.currentmember, __XLExistingRangeMembers).Count
         SET __XLTargetSet AS
           SubSet(Union(__XLExistingRangeMembers, __XLNonExistingRangeMembers), 0, 1000)
    SELECT { [Measures].[__XLRelated] } ON 0, __XLTargetSet ON 1 FROM [<cube>]

The members with data come first, the others after, and ``__XLRelated`` is 1
for a member with data and 0 for one without (the tile is greyed).

:func:`resolve_statement_sets` does this for any statement, not for this text:
it evaluates each declared set that is referred to, once, and writes its
members in place of every reference to it. A named set is static: it is
evaluated in the context of the statement's cube and slicer, not per cell. The
set algebra (``Union``, ``Except``, ``Intersect``, ``SubSet``/``Head``/``Tail``,
``Iif`` between sets, ``.Count``) is done over the member lists; anything else
is a set this gateway already evaluates, and is evaluated through the governed
Execute path. ``NonEmpty(<set>, <measures>)`` is the same path asked for
exactly the measures the statement names. With no measure named it is the
members of the set that exist in the caller's model: no measure is chosen for
the user (Bug-10965).

The ``Intersect(<hierarchy>.currentmember, <set>).Count`` measure is answered
by ``mdx_member_in_set``.

Nothing here reads the source or decides what a persona may see: every member
comes from a statement run through the gateway's own Execute path.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from itertools import product
from math import prod

from .mdx_slicer_filters import _empty_member_selection
from .mdx_set_functions import SetEvaluator, _as_set, _enumerated_tuples, _split
from .member_uname import (
    CalculatedGroupKey,
    FlatMemberLevels,
    canonical_member_uname,
    member_key_reference,
    member_reference_identity,
    member_uname_typed_key_mask,
    parse_member_uname,
    qualify_member_uname,
    synthetic_all_member_uname,
)
from .mdx_member_metadata import MemberPathResolver, WrittenMember, member_domain_from_clause
from .ts_mdx_parser import (
    MdxNode,
    ParsedMDX,
    parse_mdx,
    parse_mdx_calc_expression,
    parse_mdx_expression,
    encode_for_reference,
    statement_axis_nodes,
    statement_references,
)

# The evaluator checks a set against the cross join of the selections, one
# member list for each hierarchy, and every requested measure at each of its
# coordinates. With no measures it checks member existence.
NonEmptyEvaluator = Callable[
    [str, list[str], tuple[tuple[str, ...], ...]], Awaitable[list[str]],
]

_COMPARISONS: dict[str, Callable[[float, float], bool]] = {
    "=": lambda a, b: a == b,
    "<>": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}


def has_statement_sets(statement: str) -> bool:
    """Whether the statement declares a set of its own, or has a condition to write out."""
    if not any(word in (statement or "").casefold() for word in ("set", "nonempty")):
        return False
    parsed = parse_mdx(statement)
    return not parsed.has_error and bool(parsed.with_sets or _axis_non_empty_calls(statement, parsed))


def member_identity(member: str, flat_levels: FlatMemberLevels | None = None) -> tuple:
    """The identity of a written member or ordered tuple of members."""
    text = member.strip()
    if text.startswith("("):
        return ("tuple", tuple(member_identity(part, flat_levels) for part in _tuple_members(text)))
    # Some callers also compare unevaluated expressions such as <level>.Members.
    # Keep those opaque until the set evaluator resolves their coordinates.
    return member_reference_identity(text, flat_levels) or ("expression", text)


class MemberCanonicalizer:
    """Canonical member names for comparisons within a persona-scoped statement."""

    def __init__(
        self, statement: str, hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]],
        execute: Callable[[str], Awaitable[str]], *, flat_levels: FlatMemberLevels,
    ) -> None:
        self._statement = parse_mdx(statement)
        self._hierarchy_levels = hierarchy_levels
        self._flat_levels = flat_levels
        self._execute = execute
        self._calculated: set[str] = set()
        for m in self._statement.with_members:
            self._calculated.add(m.name.casefold())
            m_hier, _, _, _ = parse_member_uname(m.name)
            if m_hier and m_hier.casefold() in self._hierarchy_levels:
                wire = self._hierarchy_levels[m_hier.casefold()][0]
                self._calculated.add((wire + m.name[len(m_hier):]).casefold())
        self._canonical_names: dict[str, str] = {}
        # Names of members an evaluated set of this statement returned: they
        # exist, so a later reference to one is not looked up again.
        self._read_names: set[str] = set()
        self._paths: MemberPathResolver | None = None

    def verified_coordinates(self) -> set[str]:
        """Canonical names this canonicalizer resolved against the member domain."""
        return set(self._canonical_names.values())

    def hierarchy_name(self, hierarchy: str) -> str:
        scoped = self._hierarchy_levels.get(hierarchy.casefold())
        return (scoped[0] if scoped else hierarchy).casefold()

    async def coordinates(self, written: Iterable[str], *, verified: bool = False) -> list[str]:
        """The canonical name of each member or tuple, in order.

        It takes the whole list so that the members are read together; there is
        no entry for one member, which callers would loop over (Bug-17573).
        ``verified`` members came from an answer and are not read again.
        """
        written = list(written)
        if not verified:
            await self._read(written)
        names = []
        for text in written:
            parts = [await self._member(part, verified=verified) for part in _tuple_members(text)]
            names.append("(" + ", ".join(parts) + ")" if text.startswith("(") else parts[0])
        return names

    def _resolver(self) -> MemberPathResolver:
        if self._paths is None:
            self._paths = MemberPathResolver(member_domain_from_clause(self._statement), self._execute)
        return self._paths

    async def level_caption(self, hierarchy: str, level: str, caption: str) -> str:
        """Resolve a slicer caption with a declared level and no ancestor keys."""
        scoped = self._hierarchy_levels.get(hierarchy.casefold())
        if scoped is None:
            raise ValueError(f"The member hierarchy {hierarchy} is unavailable.")
        wire, levels = scoped
        is_flat = len(levels) == 1
        if is_flat and level.casefold() in self._flat_levels.get(hierarchy.casefold(), ()):
            path = (None,)
        else:
            depth = next((i for i, name in enumerate(levels, 1) if name.casefold() == level.casefold()), None)
            if depth is None:
                raise ValueError(f"The member level {level} is unavailable.")
            path = levels[:depth]
        keys = await self._resolver().resolve(
            WrittenMember(wire, tuple(path), (caption,), (False,), caption),
        )
        canonical = canonical_member_uname(wire, levels[len(path) - 1], list(keys), is_multi_level=not is_flat)
        if is_flat and canonical.casefold() in self._calculated:
            return member_key_reference(wire, list(keys))
        return canonical

    def _written_member(self, member: str, wire: str, levels, grammar: str, keys) -> WrittenMember:
        is_flat = len(levels) == 1
        return WrittenMember(
            wire, (None,) if is_flat else tuple(levels[:len(keys)]), tuple(keys),
            member_uname_typed_key_mask(member) or (False,) * len(keys),
            keys[0] if grammar == "caption" else None,
        )

    async def _read(self, written: list[str]) -> None:
        """Read the members of one set together; ``_member`` then names each."""
        pending = []
        for member in dict.fromkeys(part for text in written for part in _tuple_members(text)):
            if (
                member in self._canonical_names or member in self._read_names
                or member.casefold() in self._calculated
            ):
                continue
            hierarchy, _level, grammar, keys = parse_member_uname(member)
            scoped = self._hierarchy_levels.get(hierarchy.casefold())
            if (
                grammar in {"key", "caption"} and scoped is not None
                and 0 < len(keys) <= len(scoped[1])
                and not any(isinstance(key, CalculatedGroupKey) for key in keys)
            ):
                pending.append(self._written_member(member, *scoped, grammar, keys))
        if pending:
            await self._resolver().prime(pending)

    async def _member(self, member: str, *, verified: bool) -> str:
        if not verified and member in self._canonical_names:
            return self._canonical_names[member]
        if not verified and member in self._read_names:
            return member
        hierarchy, level, grammar, keys = parse_member_uname(member)
        # A bare saved-set reference is still expanded by the named-set owner.
        if grammar in {"invalid", "measure"}:
            return member
        if keys and isinstance(keys[-1], CalculatedGroupKey):
            scoped = self._hierarchy_levels.get(hierarchy.casefold())
            wire = scoped[0] if scoped is not None else hierarchy
            group_name = keys[-1].name.replace("]", "]]")
            declared_forms = {
                f"{prefix}.[{level.replace(']', ']]')}].[{group_name}]".casefold()
                if level is not None
                else f"{prefix}.[{group_name}]".casefold()
                for prefix in (hierarchy, wire)
            }
            if level is not None:
                declared_forms.update(
                    f"{prefix}.[{group_name}]".casefold() for prefix in (hierarchy, wire)
                )
            if declared_forms & self._calculated:
                if not verified and scoped is not None and len(keys) > 1:
                    _, levels = scoped
                    mask = member_uname_typed_key_mask(member) or (False,) * len(keys)
                    if len(keys) <= len(levels) and not all(mask[:-1]):
                        resolved_anc = list(await self._resolver().resolve(WrittenMember(
                            wire, tuple(levels[:len(keys) - 1]), tuple(keys[:-1]), tuple(mask[:-1]),
                        )))
                        resolved_ref = qualify_member_uname(
                            wire, levels[len(keys) - 1], [*resolved_anc, keys[-1]],
                        )
                        self._canonical_names[member] = resolved_ref
                        return resolved_ref
                return member
        if not verified and member.casefold() in self._calculated:
            return member
        scoped = self._hierarchy_levels.get(hierarchy.casefold())
        if scoped is None:
            raise ValueError(f"The set member {member} has no available hierarchy.")
        wire, levels = scoped
        if grammar == "all":
            return synthetic_all_member_uname(wire)
        is_flat = len(levels) == 1
        qualifiers = self._flat_levels.get(hierarchy.casefold(), ())
        if not keys or len(keys) > len(levels) or (
            level is not None and (
                level.casefold() not in qualifiers if is_flat
                else level.casefold() != levels[len(keys) - 1].casefold()
            )
        ):
            raise ValueError(f"The set member {member} has no complete hierarchy path.")
        if not verified:
            keys = list(await self._resolver().resolve(
                self._written_member(member, wire, levels, grammar, keys),
            ))
        canonical = canonical_member_uname(
            wire, levels[len(keys) - 1], keys, is_multi_level=not is_flat,
        )
        # Preserve an explicitly keyed or verified ordinary source member
        # whenever a same-named calculated member is declared in scope.
        if is_flat and canonical.casefold() in self._calculated:
            canonical = member_key_reference(wire, keys)
        if verified:
            self._read_names.add(canonical)
        else:
            self._canonical_names[member] = canonical
        return canonical


def normalize_set_name(name: str) -> str:
    """A set's name as declared or referred to: ``s`` and ``[s]`` are one set."""
    text = name.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].replace("]]", "]")
    return text.casefold()


def _tuple_members(written: str) -> list[str]:
    """The members of one tuple: ``(a, b)`` is two members, ``a`` is one."""
    text = written.strip()
    if not text.startswith("("):
        return [text]
    expression = parse_mdx_expression(text)
    if (
        expression.has_error or len(expression.nodes) != 1
        or expression.nodes[0].kind != "group"
    ):
        raise ValueError(f"The tuple {text} could not be read.")
    parts = expression.nodes[0].args()
    if any(len(part) != 1 or part[0].kind != "ref" for part in parts):
        raise ValueError(f"The tuple {text} could not be read.")
    return [part[0].text.strip() for part in parts]


def _non_empty_contexts(
    context: list[str], flat_levels: FlatMemberLevels | None, checked: frozenset[str],
) -> tuple[list[str], list[tuple[tuple[str, ...], ...]]]:
    """The measures and the selections of a cross product, one check each.

    A selection holds members of one level for each hierarchy. All restricts
    nothing, so it is a selection without its hierarchy. A hierarchy of the
    *checked* set cannot stand beside it, so each of its members is one check.
    """
    by_hierarchy: dict[str, dict[tuple, str]] = {}
    shapes: set[tuple[str, ...]] = set()
    distinct: set[frozenset[tuple]] = set()
    measures: list[str] = []
    selections: dict[str, dict[object, list[str]]] = {}
    for written in context:
        identities = []
        for member in _tuple_members(written):
            identity = member_reference_identity(member, flat_levels)
            if identity is None:
                raise ValueError(f"The NONEMPTY context member {member} could not be read.")
            hierarchy, level = identity[0], identity[1]
            if any(hierarchy == prior[0] for prior in identities):
                raise ValueError("The NONEMPTY context tuple repeats a hierarchy.")
            identities.append(identity)
            if identity in by_hierarchy.setdefault(hierarchy, {}):
                continue
            by_hierarchy[hierarchy][identity] = member
            grammar = parse_member_uname(member)[2]
            if grammar == "measure":
                measures.append(member)
                continue
            groups = selections.setdefault(hierarchy, {})
            if grammar == "all":
                groups[None] = []
            else:
                groups.setdefault(identity if hierarchy in checked else level, []).append(member)
        shapes.add(tuple(sorted(identity[0] for identity in identities)))
        distinct.add(frozenset(identities))
    expected = prod(len(members) for members in by_hierarchy.values())
    if len(shapes) != 1 or len(distinct) != expected:
        raise ValueError(
            "MDX NONEMPTY() is supported with measures, or the cross join of "
            "measures and member sets, as its second argument."
        )
    lists = [[tuple(group) for group in selections[hierarchy].values()] for hierarchy in sorted(selections)]
    return measures, [tuple(group for group in groups if group) for groups in product(*lists)]


class _SetScope:
    """Evaluates set expressions against the sets the statement declares.

    A declared set is evaluated the first time something refers to it, and
    once: a set nothing refers to is never evaluated.
    """

    def __init__(
        self,
        definitions: dict[str, MdxNode],
        evaluate: SetEvaluator,
        non_empty: NonEmptyEvaluator,
        flat_levels: FlatMemberLevels | None,
        member_paths: MemberCanonicalizer | None,
    ) -> None:
        self._definitions = definitions
        self._evaluate = evaluate
        self._non_empty = non_empty
        self._flat_levels = flat_levels
        self._member_paths = member_paths
        self._sets: dict[str, list[str]] = {}
        self._evaluating: list[str] = []

    def declares(self, name: str) -> bool:
        return normalize_set_name(name) in self._definitions

    async def declared(self, name: str) -> list[str]:
        """The members of the declared set *name*."""
        key = normalize_set_name(name)
        if key not in self._sets:
            if key in self._evaluating:
                raise ValueError(f"The set {name} is defined in terms of itself.")
            self._evaluating.append(key)
            try:
                self._sets[key] = await self.members(self._definitions[key])
            finally:
                self._evaluating.pop()
        return list(self._sets[key])

    def _declared_name(self, node: MdxNode) -> str | None:
        """The declared set a bare name refers to, if it is one."""
        if node.kind == "name":
            name = node.text
        elif (
            node.kind == "ref" and len(node.segments) == 1
            and node.segments[0].kind in ("ident", "name")
        ):
            name = node.segments[0].text
        else:
            return None
        return name if self.declares(name) else None

    async def _written(self, node: MdxNode) -> str:
        """The node's text with every declared set written out as its members."""
        spans: list[tuple[int, int, str]] = []
        for inner in node.walk():
            name = self._declared_name(inner)
            if name is not None:
                spans.append((inner.start, inner.end, _as_set(await self.declared(name))))
            elif inner.kind == "ref" and len(inner.segments) > 1:
                first = inner.segments[0]
                if first.kind == "ident" and self.declares(first.text):
                    spans.append(
                        (first.start, first.end, _as_set(await self.declared(first.text)))
                    )
        text = node.text
        for start, end, replacement in sorted(set(spans), reverse=True):
            text = text[:start - node.start] + replacement + text[end - node.start:]
        return text

    @staticmethod
    def _one(argument: tuple[MdxNode, ...], what: str) -> MdxNode:
        if len(argument) != 1:
            raise ValueError(f"MDX {what} could not be read as one expression.")
        return argument[0]

    async def iif_result(self, node: MdxNode) -> MdxNode:
        args = node.args()
        if len(args) != 3:
            raise ValueError("MDX IIF() needs a condition and two results.")
        chosen = args[1] if await self.condition(self._one(args[0], "IIF condition")) else args[2]
        return self._one(chosen, "IIF result")

    async def members(self, node: MdxNode) -> list[str]:
        """The tuples of a set expression, in set order."""
        name = self._declared_name(node)
        if name is not None:
            return await self.declared(name)
        if node.kind == "ref" and node.segments and all(
            segment.kind in ("name", "key") for segment in node.segments
        ):
            return await self._coordinates([node.text.strip()])
        if node.kind == "name":
            raise ValueError(
                f"The set {node.text} is not defined in this statement or in "
                "the model."
            )
        if node.kind == "group" and len(node.items) == 1:
            return await self.members(node.items[0])
        if node.kind == "set":
            literal = _enumerated_tuples(node.text)
            if literal is not None:
                return await self._coordinates(literal)
            out: list[str] = []
            for part in node.args():
                if part:
                    out.extend(await self.members(self._one(part, "set element")))
            return out
        if node.kind == "call":
            name = node.name.casefold()
            args = node.args()
            if name in ("union", "except", "intersect"):
                return await self._combine(name, args)
            if name in ("subset", "head", "tail"):
                return await self._slice(name, args)
            if name == "iif":
                return await self.members(await self.iif_result(node))
            if name == "nonempty":
                return await self._non_empty_members(args)
            if name == "crossjoin":
                return await self._cross_join(args)
        # Any other set (a level's members, TopCount, Filter, a saved set that
        # was inlined, ...) is one the governed Execute path evaluates.
        return await self._coordinates(
            await self._evaluate(await self._written(node), False), verified=True,
        )

    async def _coordinates(self, members: list[str], *, verified: bool = False) -> list[str]:
        if self._member_paths is None:
            return members
        return await self._member_paths.coordinates(members, verified=verified)

    async def _combine(self, name: str, args: list[tuple[MdxNode, ...]]) -> list[str]:
        keep_duplicates = (
            len(args) == 3 and len(args[2]) == 1
            and args[2][0].text.strip().casefold() == "all"
        )
        if len(args) not in (2, 3) or (len(args) == 3 and not keep_duplicates):
            raise ValueError(f"MDX {name.upper()}() needs two sets.")
        left = await self.members(self._one(args[0], f"{name.upper()} set"))
        right = await self.members(self._one(args[1], f"{name.upper()} set"))
        right_ids = {member_identity(m, self._flat_levels) for m in right}
        if name == "union":
            combined = left + right
        elif name == "except":
            combined = [m for m in left if member_identity(m, self._flat_levels) not in right_ids]
        else:
            combined = [m for m in left if member_identity(m, self._flat_levels) in right_ids]
        if keep_duplicates:
            return combined
        seen: set[tuple] = set()
        out: list[str] = []
        for member in combined:
            identity = member_identity(member, self._flat_levels)
            if identity not in seen:
                seen.add(identity)
                out.append(member)
        return out

    async def _slice(self, name: str, args: list[tuple[MdxNode, ...]]) -> list[str]:
        if not args or not args[0]:
            raise ValueError(f"MDX {name.upper()}() needs a set argument.")
        source = await self.members(self._one(args[0], f"{name.upper()} set"))
        numbers = [
            await self._whole(self._one(a, f"{name.upper()} position"), name)
            for a in args[1:]
        ]
        if name == "subset":
            if not 1 <= len(numbers) <= 2:
                raise ValueError("MDX SUBSET() needs a start position.")
            start = max(numbers[0], 0)
            if len(numbers) == 2:
                return source[start:start + max(numbers[1], 0)]
            return source[start:]
        if len(numbers) > 1:
            raise ValueError(f"MDX {name.upper()}() takes a set and a count.")
        count = numbers[0] if numbers else 1
        if count <= 0:
            return []
        return source[:count] if name == "head" else source[-count:]

    async def _non_empty_members(self, args: list[tuple[MdxNode, ...]]) -> list[str]:
        if len(args) not in (1, 2) or not args[0]:
            raise ValueError("MDX NONEMPTY() needs a set and, optionally, a set of measures.")
        source = self._one(args[0], "NONEMPTY set")
        if _empty_member_selection((source,)):
            return []
        context: list[str] = []
        measures: list[str] = []
        selections: list[tuple[tuple[str, ...], ...]] = []
        if len(args) == 2:
            crossed = _split(args[1], "*")
            context = await (
                self._cross_join(crossed) if len(crossed) > 1
                else self.members(self._one(args[1], "NONEMPTY context"))
            )
            if not context:
                # Nothing to have a value for: no member qualifies.
                return []
            measures, selections = _non_empty_contexts(context, self._flat_levels, frozenset())
        if not any(selections):
            return await self._coordinates(
                await self._non_empty(await self._written(source), measures, ()),
                verified=True,
            )
        # Evaluate a context-sensitive set (such as Filter) before applying
        # any of the second argument's coordinates.
        candidates = [
            (member, member_identity(member, self._flat_levels))
            for member in await self.members(source)
        ]
        if not candidates:
            return []
        checked = frozenset(
            parse_member_uname(part)[0].casefold() for member, _ in candidates for part in _tuple_members(member)
        )
        measures, selections = _non_empty_contexts(context, self._flat_levels, checked)
        self._refuse_levels_beside_own_field([member for member, _ in candidates], selections)
        written = ", ".join(member for member, _ in candidates)
        candidate_ids = {identity for _, identity in candidates}
        present: set[tuple] = set()
        for selection in selections:
            members = await self._non_empty(written, measures, selection)
            identities = {
                member_identity(member, self._flat_levels)
                for member in await self._coordinates(members, verified=True)
            }
            if not identities.issubset(candidate_ids):
                raise ValueError("NonEmpty requires a complete candidate set in its original order.")
            present.update(identities)
        return [member for member, identity in candidates if identity in present]

    def _refuse_levels_beside_own_field(
        self, candidates: list[str], selections: list[tuple[tuple[str, ...], ...]],
    ) -> None:
        """A member of the second set leaves only its own members of the same
        field, so a list of several levels of that field cannot be checked."""
        levels: dict[str, set[object]] = {}
        for identity in (
            member_reference_identity(part, self._flat_levels)
            for candidate in candidates for part in _tuple_members(candidate)
        ):
            if identity is not None:
                levels.setdefault(identity[0], set()).add((identity[1], len(identity[2])))
        for member in (group[0] for selection in selections for group in selection):
            field = parse_member_uname(member)[0]
            if len(levels.get(field.casefold(), ())) > 1:
                raise ValueError(
                    f"NonEmpty() lists members of several levels of {field}, such as its total beside its "
                    f"members, and its second set names {member} of the same field, which is not supported. "
                    "Remove that field from the second set, or ask for each level in a separate set."
                )

    async def _cross_join(self, args: list[tuple[MdxNode, ...]]) -> list[str]:
        if len(args) < 2:
            raise ValueError("MDX CROSSJOIN() needs at least two sets.")
        crossed: list[list[str]] = [[]]
        for argument in args:
            members = await self.members(self._one(argument, "CROSSJOIN set"))
            crossed = [
                left + _tuple_members(member) for left in crossed for member in members
            ]
        return ["(" + ", ".join(parts) + ")" for parts in crossed]

    async def _whole(self, node: MdxNode, function: str) -> int:
        value = await self.number(node)
        if value != int(value):
            raise ValueError(
                f"MDX {function.upper()}() needs a whole number for its "
                f"position or count; '{node.text.strip()}' is {value}."
            )
        return int(value)

    async def number(self, node: MdxNode) -> float:
        """The value of a numeric expression over literals and set sizes."""
        if node.kind == "number":
            return float(node.text)
        if node.kind == "group" and len(node.items) == 1:
            return await self.number(node.items[0])
        if node.kind == "unary" and node.name in ("-", "+"):
            value = await self.number(node.items[0])
            return -value if node.name == "-" else value
        if node.kind == "binary" and node.name in ("+", "-", "*", "/"):
            left = await self.number(node.items[0])
            right = await self.number(node.items[1])
            if node.name == "+":
                return left + right
            if node.name == "-":
                return left - right
            if node.name == "*":
                return left * right
            if right == 0:
                raise ValueError("MDX set expression divides by zero.")
            return left / right
        if node.kind == "ref" and len(node.segments) >= 2:
            last = node.segments[-1]
            if last.kind == "ident" and last.dotted and last.text.casefold() == "count":
                first = node.segments[0]
                if len(node.segments) == 2 and first.kind == "ident":
                    if not self.declares(first.text):
                        raise ValueError(
                            f"The set {first.text} is not defined in this "
                            "statement or in the model."
                        )
                    return float(len(await self.declared(first.text)))
                operand = node.text[:node.segments[-2].end - node.start]
                return float(len(await self._evaluate(operand, False)))
        if node.kind == "access" and node.name.casefold() == "count" and len(node.items) == 1:
            return float(len(await self.members(node.items[0])))
        if node.kind == "call" and node.name.casefold() == "count":
            args = node.args()
            if len(args) == 1 and args[0]:
                return float(len(await self.members(self._one(args[0], "COUNT set"))))
        if node.kind == "call" and node.name.casefold() == "iif":
            return await self.number(await self.iif_result(node))
        raise ValueError(
            f"MDX set expression '{node.text.strip()}' is not a number this "
            "server can evaluate for a set position or count."
        )

    async def condition(self, node: MdxNode) -> bool:
        if node.kind == "group" and len(node.items) == 1:
            return await self.condition(node.items[0])
        if node.kind == "binary":
            operator = node.name.strip().casefold()
            if operator in ("and", "or"):
                left = await self.condition(node.items[0])
                right = await self.condition(node.items[1])
                return (left and right) if operator == "and" else (left or right)
            compare = _COMPARISONS.get(operator)
            if compare is not None:
                return compare(
                    await self.number(node.items[0]), await self.number(node.items[1]),
                )
        raise ValueError(
            f"MDX condition '{node.text.strip()}' cannot be evaluated for a set."
        )


def _set_definitions(parsed: ParsedMDX) -> dict[str, MdxNode]:
    definitions: dict[str, MdxNode] = {}
    for declared in parsed.with_sets:
        tree = parse_mdx_calc_expression(declared.expression)
        if tree is None or declared.span[0] < 0:
            raise ValueError(f"The set {declared.name} could not be read.")
        definitions[normalize_set_name(declared.name)] = tree
    return definitions


async def resolve_subselect_conditionals(
    statement: str,
    evaluator_for: Callable[[str], SetEvaluator],
    non_empty_for: Callable[[str], NonEmptyEvaluator],
    *, flat_levels: FlatMemberLevels, member_paths: MemberCanonicalizer,
) -> str:
    """Write conditional and NonEmpty subselect populations in their own context."""
    if not any(name in statement.casefold() for name in ("iif", "nonempty")):
        return statement
    parsed = parse_mdx(statement)
    if parsed.has_error or parsed.subselect is None:
        return statement
    axes = statement_axis_nodes(statement) or ()
    levels: list[ParsedMDX] = []
    level = parsed.subselect
    while level is not None:
        levels.append(level)
        level = level.subselect

    def non_empty_call(node: MdxNode) -> bool:
        return node.kind == "call" and node.name.casefold() == "nonempty"

    text = statement
    inner_delta = 0
    declarations = " ".join(statement[start:end] for start, end in (m.span for m in parsed.with_members))
    with_members = f"WITH {declarations} " if declarations else ""
    # An enclosing subselect sees the already reduced subselect below it.
    for level in reversed(levels):
        start, end = level.from_where_span
        population_axes = [
            node for node in axes
            if level.select_statement_span[0] <= node.start < node.end <= start
            and any(node.text == axis.raw_expr for axis in level.axes)
            and (node.kind == "call" and node.name.casefold() == "iif"
                 or any(non_empty_call(child) for child in node.walk()))
        ]
        if not population_axes:
            continue
        context = f"{with_members}SELECT {{}} ON 0 {text[start:end + inner_delta]}"
        scope = _SetScope(
            _set_definitions(parsed), evaluator_for(context), non_empty_for(context),
            flat_levels, member_paths,
        )

        async def reduce_non_empty(node: MdxNode) -> str:
            expression = node.text
            for child in reversed(node.items):
                if any(non_empty_call(part) for part in child.walk()):
                    replacement = await reduce_non_empty(child)
                    first, last = child.start - node.start, child.end - node.start
                    expression = expression[:first] + replacement + expression[last:]
            if not non_empty_call(node):
                return expression
            operation = parse_mdx_calc_expression(expression)
            if operation is None or not non_empty_call(operation):
                raise ValueError("The NonEmpty() subselect set could not be read.")
            return _as_set(await scope.members(operation))

        for node in reversed(population_axes):
            if node.kind == "call" and node.name.casefold() == "iif":
                result = parse_mdx_calc_expression(node.text)
                if result is None:
                    raise ValueError("The IIF() set in the subselect could not be read.")
                while result.kind == "call" and result.name.casefold() == "iif":
                    result = await scope.iif_result(result)
                reduced = await reduce_non_empty(result)
                members = _enumerated_tuples(reduced)
                if members is None:
                    raise ValueError("The IIF() subselect must select an explicit set of members or tuples.")
                replacement = _as_set(await member_paths.coordinates(members))
            else:
                replacement = await reduce_non_empty(node)
            text = text[:node.start] + replacement + text[node.end:]
            inner_delta += len(replacement) - (node.end - node.start)
    return text


def _axis_non_empty_calls(statement: str, parsed: ParsedMDX) -> list[MdxNode]:
    """The axis ``NonEmpty`` calls whose second set names a field.

    That set only decides which members stay. The readers of an axis take every
    field in its text as a field of the report, so the call is written out first.
    """
    found: list[MdxNode] = []
    if parsed.has_error or parsed.is_drillthrough or "nonempty" not in statement.casefold():
        return found

    def visit(node: MdxNode) -> None:
        args = node.args()
        if node.kind == "call" and node.name.casefold() == "nonempty" and len(args) == 2 and _fields(args[1]):
            found.append(node)
            return
        for item in node.items:
            visit(item)

    for node in statement_axis_nodes(statement) or ():
        if node.start < parsed.from_clause_span[0]:
            visit(node)
    return found


def _fields(nodes: Iterable[MdxNode]) -> set[tuple[str, ...]]:
    """The hierarchies, the sets by name and the StrToSet texts in an expression."""
    named = (
        tuple(segment.text.casefold() for segment in ref.segments[:2]) or (ref.text.casefold(),)
        for node in nodes for ref in node.walk() if ref.kind in ("ref", "name", "string")
    )
    return {name for name in named if name[0] != "measures"}


async def resolve_statement_sets(
    statement: str, evaluate: SetEvaluator, non_empty: NonEmptyEvaluator,
    *, flat_levels: FlatMemberLevels | None = None,
    member_paths: MemberCanonicalizer | None = None,
) -> str:
    """Write every set the statement declares as the members it evaluates to.

    Returns the statement without its ``WITH SET`` declarations and with each
    reference to one replaced by ``{member, ...}``. Raises ValueError (a
    client fault) when a set cannot be evaluated; nothing is guessed.
    """
    parsed = parse_mdx(statement)
    conditions = _axis_non_empty_calls(statement, parsed)
    if parsed.has_error or not (parsed.with_sets or conditions):
        return statement
    sliced = _fields(
        ref.node for ref in statement_references(statement) if ref.node.start >= parsed.from_clause_span[1]
    )
    for node in conditions:
        if sliced & _fields(node.args()[1]):
            # The member of the second set would replace the slicer's, not meet it.
            raise ValueError(
                f"{node.text.strip()} names a field in its second set that the slicer (WHERE) also "
                "selects, which is not supported. Remove the field from one of them."
            )
    scope = _SetScope(_set_definitions(parsed), evaluate, non_empty, flat_levels, member_paths)

    set_spans = [s.span for s in parsed.with_sets]
    replacements: list[tuple[int, int, str]] = [
        (node.start, node.end, _as_set(await scope.members(node))) for node in conditions
    ]
    done = set_spans + [(node.start, node.end) for node in conditions]
    for reference in statement_references(statement):
        node = reference.node
        if reference.declared or any(a <= node.start < b for a, b in done):
            continue
        if node.kind == "name":
            target, start, end = node.text, node.start, node.end
        elif node.kind == "ref" and node.segments and (
            node.segments[0].kind == "ident"
            or (len(node.segments) == 1 and node.segments[0].kind == "name")
        ):
            first = node.segments[0]
            target, start, end = first.text, first.start, first.end
        else:
            continue
        if scope.declares(target) and not reference.applied:
            replacements.append((
                start, end, encode_for_reference(_as_set(await scope.declared(target)), reference),
            ))
    if not parsed.with_members and parsed.with_clause_span[0] >= 0:
        replacements.append((*parsed.with_clause_span, ""))
    else:
        replacements.extend((start, end, "") for start, end in set_spans)
    text = statement
    for start, end, replacement in sorted(replacements, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text
