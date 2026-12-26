"""Session-scoped calculated members: CREATE SESSION MEMBER / DROP MEMBER.

Excel's MDX Calculated Measure and MDX Calculated Member define their member
once per session with ``CREATE SESSION MEMBER <cube>.<member> AS <expression>``
and then use it by name in ordinary queries (Bug-10936).

This module only remembers the definitions, per XMLA session and catalog, and
writes them back into a later statement of the same session as ``WITH MEMBER``
declarations. Nothing is evaluated here: the statement that comes out is an
ordinary MDX statement, and the calculated-member owner
(``mdx_calc_members``) validates and evaluates it exactly as it does for a
member the client declared inline.
"""
from __future__ import annotations

from typing import Any

from shared.config.bootstrap import system_snapshot_get

from src.dax import session_store
from src.dax.mdx_calc_members import parse_calc_members
from src.dax.member_uname import (
    CalculatedGroupKey,
    calc_group_declared_path,
    calc_group_reference_path,
    canonical_member_uname,
    is_reserved_calc_group_reference,
)
from src.dax.subtotal_engine import drilled_all_hierarchy
from src.dax.ts_mdx_parser import (
    SessionMemberStatement,
    expression_references,
    parse_mdx,
    parse_mdx_expression,
    statement_axis_nodes,
    statement_references,
)

_STATE_KEY = "calculated_members"

Identity = tuple[tuple[str, str], ...]


def _identity(segments) -> Identity:
    return tuple((kind, text) for kind, text, _dotted in calc_group_reference_path(segments))


def _member_name(written: str, catalog: str) -> tuple[str, Identity]:
    """The member's unique name without its cube qualifier, and its identity.

    A CREATE names the member inside a cube (``[cube].[Measures].[x]`` or
    ``CURRENTCUBE.[Measures].[x]``); queries name it without the cube.
    """
    parsed = parse_mdx_expression(written)
    if parsed.has_error or len(parsed.nodes) != 1 or parsed.nodes[0].kind != "ref":
        raise ValueError(f"The calculated member name {written} could not be read.")
    segments = parsed.nodes[0].segments
    first = segments[0]
    cube_qualified = len(segments) >= 3 and (
        (first.kind == "ident" and first.text.casefold() == "currentcube")
        or (first.kind == "name" and first.text.casefold() == catalog.casefold())
        or (
            first.text.casefold() != "measures"
            and segments[1].text.casefold() == "measures"
        )
    )
    if cube_qualified:
        segments = segments[1:]
    if any(segment.kind == "key" for segment in segments[:-1]) and segments[-1].kind == "name":
        raise ValueError(
            f"The calculated member '{segments[-1].text}' cannot be placed below one item of a "
            "hierarchy. Select the items in the PivotTable and use Group Selection instead."
        )
    if len(segments) < 2 or any(segment.kind != "name" for segment in segments):
        raise ValueError(
            f"The calculated member name {written} must be a bracketed member "
            "name such as [Measures].[My measure]."
        )
    return written[segments[0].start:segments[-1].end], _identity(segments)


async def apply_statement(
    session_id: str, catalog: str, statement: str, parsed: SessionMemberStatement,
) -> None:
    """Create, replace or drop the session's calculated members.

    Raises ValueError (a client fault) when there is no session to hold the
    member, when the definition is not a formula the calculated-member owner
    accepts, or when a new member would pass the session's limit
    (``gateway.xmla_session_calculated_member_limit``, all catalogs together;
    replacing a member takes no further place).
    """
    if parsed.created is not None:
        definition = parsed.created
        name, identity = _member_name(definition.name, catalog)
        # The owner of calculated members decides whether this is a formula.
        parse_calc_members([definition])
        entry = {
            "name": name,
            "expression": definition.expression,
            # ``AS <expression>[, PROPERTY = value ...]`` exactly as written.
            "definition": statement[definition.name_span[1]:definition.span[1]],
        }
        removed = {identity}
    else:
        entry = None
        removed = {_member_name(name, catalog)[1] for name in parsed.dropped}
    limit = int(system_snapshot_get("gateway.xmla_session_calculated_member_limit"))

    def update(members: dict[str, list[dict[str, Any]]] | None):
        members = members or {}
        existing = members.get(catalog, [])
        defined = [m for m in existing if _stored_identity(m) not in removed]
        if entry is not None:
            if len(defined) == len(existing) and sum(map(len, members.values())) >= limit:
                raise ValueError(
                    f"This connection has reached its limit of {limit} calculated "
                    "members. Remove a calculated member before creating another."
                )
            defined.append(entry)
        members[catalog] = defined
        return members

    if not await session_store.update_state(session_id, _STATE_KEY, update):
        raise ValueError(
            "A calculated member can only be created inside a session. "
            "Reconnect and try again."
        )


def _stored_identity(member: dict[str, Any]) -> Identity:
    return _identity(parse_mdx_expression(member["name"]).nodes[0].segments)


async def session_members(session_id: str, catalog: str) -> list[dict[str, Any]]:
    """The session's calculated members for one catalog, in creation order."""
    if not session_id:
        return []
    members = await session_store.get_state(session_id, _STATE_KEY) or {}
    return list(members.get(catalog) or [])


def calculated_measures(
    members: list[dict[str, Any]], measures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Catalogue entries for the session's calculated measures.

    Shaped like the model's measures so the Discover row builders list them;
    ``calculated_expression`` marks them as calculated members. A name the
    model already uses is not listed twice.
    """
    taken = {str(measure.get("name") or "").casefold() for measure in measures}
    out: list[dict[str, Any]] = []
    for member in members:
        identity = _stored_identity(member)
        if len(identity) != 2 or identity[0][1] != "measures":
            continue
        name = parse_mdx_expression(member["name"]).nodes[0].segments[1].text
        if name.casefold() in taken:
            continue
        out.append({
            "name": name,
            "display_name": name,
            "description": "",
            "display_folder": "",
            "default_agg": "calculated",
            "is_hidden": False,
            "calculated_expression": member.get("expression", ""),
        })
    return out


def _group_parts(member: dict[str, Any]) -> tuple[Identity, str, str] | None:
    """Hierarchy identity, hierarchy text and name of a member created on a field.

    Only a member of the hierarchy itself or of its All member: those are the
    ones a reserved calculated-group unique name addresses.
    """
    segments = parse_mdx_expression(member["name"]).nodes[0].segments
    path = calc_group_declared_path(_identity(segments))
    if len(path) != 3:
        return None
    return path[:2], member["name"][segments[0].start:segments[1].end], segments[-1].text


def calculated_groups(
    members: list[dict[str, Any]], hierarchies: list[str],
) -> dict[str, list[str]]:
    """Names of the session's calculated members on each of *hierarchies*."""
    wanted = {
        _identity(parse_mdx_expression(hierarchy).nodes[0].segments): hierarchy
        for hierarchy in hierarchies
    }
    out: dict[str, list[str]] = {}
    for parts in filter(None, map(_group_parts, members)):
        if parts[0] in wanted:
            out.setdefault(wanted[parts[0]], []).append(parts[2])
    return out


def _listed_hierarchy(node) -> Identity | None:
    """The hierarchy whose whole member list *node* writes, else None."""
    path = drilled_all_hierarchy(node)
    if path is None and node.kind == "ref":
        segments = node.segments
        if (
            len(segments) in (3, 4)
            and segments[-1].kind == "ident" and segments[-1].text.casefold() == "members"
            and all(segment.kind == "name" for segment in segments[:-1])
        ):
            path = calc_group_reference_path(segments[:2])
    return tuple(part[:2] for part in path) if path is not None else None


def add_calculated_groups(statement: str, members: list[dict[str, Any]]) -> str:
    """Write the session's groups into each ``AddCalculatedMembers({<field>})``.

    Excel asks for every field this way, and the function means exactly that:
    the listed members plus the calculated members of the same hierarchy.
    """
    groups = [parts for parts in map(_group_parts, members) if parts is not None]
    if not groups:
        return statement
    insertions: dict[int, str] = {}
    for root in statement_axis_nodes(statement) or ():
        for call in root.walk():
            if call.kind != "call" or call.name.casefold() != "addcalculatedmembers":
                continue
            arguments = call.args()
            if len(arguments) != 1 or len(arguments[0]) != 1 or arguments[0][0].kind != "set":
                continue
            listed = arguments[0][0]
            elements = [item[0] for item in listed.args() if len(item) == 1]
            hierarchies = {_listed_hierarchy(node) for node in elements}
            written = {
                _identity(node.segments) for node in elements if node.kind == "ref"
            }
            names = [
                canonical_member_uname(
                    text, "", [CalculatedGroupKey(name)], is_multi_level=False,
                )
                for hierarchy, text, name in groups
                if hierarchy in hierarchies
                and (*hierarchy, ("name", CalculatedGroupKey(name).identity_key)) not in written
            ]
            if names:
                insertions[listed.end - 1] = "".join(f", {name}" for name in names)
    for at in sorted(insertions, reverse=True):
        statement = statement[:at] + insertions[at] + statement[at:]
    return statement


def _referenced(references, identities: dict[Identity, int]) -> set[int]:
    found: set[int] = set()
    for reference in references:
        if reference.node.kind != "ref" or getattr(reference, "declared", False):
            continue
        segments = reference.node.segments
        identity = _identity(segments)
        reserved = is_reserved_calc_group_reference(segments)
        for known, index in identities.items():
            if reserved:
                known = calc_group_declared_path(known)
            if identity[:len(known)] == known:
                found.add(index)
    return found


def declare_in_statement(statement: str, members: list[dict[str, Any]]) -> str:
    """Write the session members a statement uses into its WITH clause.

    Only members the statement references (directly, or through another
    session member) are declared, and never one the statement declares itself.
    """
    if not members:
        return statement
    statement = add_calculated_groups(statement, members)
    parsed = parse_mdx(statement)
    if parsed.has_error:
        return statement
    identities = {_stored_identity(member): i for i, member in enumerate(members)}
    own = {
        _identity(parse_mdx_expression(member.name).nodes[0].segments)
        for member in parsed.with_members
        if not parse_mdx_expression(member.name).has_error
        and parse_mdx_expression(member.name).nodes
    }
    needed = _referenced(statement_references(statement), identities)
    pending = list(needed)
    while pending:
        definition = members[pending.pop()]["definition"]
        for index in _referenced(expression_references(definition), identities):
            if index not in needed:
                needed.add(index)
                pending.append(index)
    declarations = " ".join(
        f"MEMBER {member['name']}{member['definition']}"
        for i, member in enumerate(members)
        if i in needed and _stored_identity(member) not in own
    )
    if not declarations:
        return statement
    with_start = parsed.with_clause_span[0]
    if with_start >= 0:
        at = with_start + len("WITH")
        return f"{statement[:at]} {declarations}{statement[at:]}"
    at = parsed.select_statement_span[0]
    if at < 0:
        return statement
    return f"{statement[:at]}WITH {declarations} {statement[at:]}"
