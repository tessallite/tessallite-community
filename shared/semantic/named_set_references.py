"""Resolve the names in a list's MDX expression over a model surface.

One reading of the XMLA names a client uses: ``[Dimensions].[X]``,
``[Hierarchies].[X]``, ``[Time].[X]``, ``[X].[X]``, hierarchy levels, member
keys and ``[Measures].[X]``. The catalogue binds a list with it, and saving,
restoring and importing a list refuse what it cannot resolve.
"""
from __future__ import annotations

from collections.abc import Collection

from shared.semantic.mdx_named_set_references import named_set_reference_name
from shared.semantic.named_set_binding import NamedSetSurface
from shared.semantic.ts_mdx_parser import MdxReference, expression_references
from shared.typed_member_ref import is_all_member_token


MAX_NAMED_SET_EXPRESSION_CHARS = 1_000_000


def mdx_references(expression: str) -> list[MdxReference]:
    # Apply the expansion budget even to an initial dependency scan or an
    # unsaved expression. Only the parser caches small inputs.
    if len(expression) > MAX_NAMED_SET_EXPRESSION_CHARS:
        raise ValueError("Named-set expression is too large")
    return expression_references(
        expression, include_single_quoted_bodies=False, require_valid=True,
        require_valid_embedded=True,
    )


def binding_references(expression: str, surface: NamedSetSurface) -> list[list[str]]:
    """The logical fields a list expression addresses; ``ValueError`` if one is unknown."""
    chains: dict[tuple[str, ...], None] = {}
    for ref in mdx_references(expression):
        for chain in _reference_chains(ref, surface):
            chains[chain] = None
    return [list(chain) for chain in chains]


def _reference_names(ref: MdxReference) -> list[str]:
    names = []
    for segment in ref.node.segments:
        if segment.kind != "name":
            break
        names.append(segment.text)
    return names


def _reference_chains(ref: MdxReference, surface: NamedSetSurface) -> list[tuple[str, ...]]:
    segments = ref.node.segments
    if ref.node.kind != "ref" or not segments or segments[0].kind == "key":
        return []
    names = _reference_names(ref)
    if not names:
        raise ValueError("Reference has no model name")
    tail = segments[len(names):]
    if any(segment.kind == "name" for segment in tail):
        raise ValueError("Unexpected name after a member key or property")
    if names[0].casefold() == "measures":
        if len(names) != 2 or any(segment.kind == "key" for segment in tail):
            raise ValueError("Invalid measure reference")
        return [tuple(names)]
    return [(column,) for column in _dimension_reference_columns(names, tail, surface)]


def _binds(ref: MdxReference, surface: NamedSetSurface) -> bool:
    try:
        chains = _reference_chains(ref, surface)
    except ValueError:
        return False
    return all(
        surface.resolve_measure(chain[1]) if len(chain) == 2 else surface.resolve_dimension(chain[0])
        for chain in chains
    )


def named_set_reference_error(
    expression: str, surface: NamedSetSurface, set_names: Collection[str] = (),
) -> str | None:
    """Why a list expression cannot be saved over *surface*, or ``None``.

    The names are read as the catalogue reads them before it offers a list to a
    client, so a list that a client can use is never refused. *set_names* are
    the other lists of the model, in lower case: a list may build on them.
    The text names every value that the surface does not have. It never says
    whether such a value exists elsewhere.
    """
    try:
        references = mdx_references(expression)
    except (ValueError, RecursionError):
        return "The expression cannot be read as an MDX set."
    missing: dict[str, None] = {}
    for ref in references:
        set_name = named_set_reference_name(ref)
        if set_name in set_names:
            continue
        if ref.node.kind != "ref":
            if set_name is not None:
                missing[ref.node.text] = None
        elif not _binds(ref, surface):
            missing[".".join(f"[{name}]" for name in _reference_names(ref))] = None
    if not missing:
        return None
    return (
        f"These names are not available in this model: {', '.join(missing)}. Check the spelling, "
        "and write a hierarchy level as [Hierarchy].[Hierarchy].[Level]."
    )


def _dimension_reference_columns(names, tail, surface: NamedSetSurface) -> list[str]:
    """Translate a parsed MDX reference to the logical columns it addresses."""
    root = names[0].casefold()
    if len(names) == 1:
        if root in surface.dimensions:
            return [names[0]]
        levels = surface.levels.get(root)
        return _hierarchy_columns(levels.values(), surface) if levels else [names[0]]
    hierarchy = names[1].casefold()
    if root != hierarchy and root not in {"dimensions", "hierarchies", "time"}:
        raise ValueError("Unknown hierarchy owner")

    levels = surface.levels.get(hierarchy) if root != "dimensions" else None
    if levels is None and root == "hierarchies":
        raise ValueError("Unknown hierarchy")
    if len(names) > 3:
        raise ValueError("Unexpected name after a hierarchy level")
    if len(names) == 2:
        return _hierarchy_columns(levels.values(), surface) if levels else [names[1]]

    level = names[2].casefold()
    if levels and level in levels:
        ordered = list(levels)
        end = ordered.index(level) + 1
        key_count = max(1, sum(segment.kind == "key" for segment in tail))
        if key_count > end:
            raise ValueError("Member key path exceeds its hierarchy depth")
        return _hierarchy_columns([levels[name] for name in ordered[end - key_count:end]], surface)
    if not levels and level == hierarchy:
        return [names[1]]
    if is_all_member_token(names[2]) and not any(segment.kind == "key" for segment in tail):
        return _hierarchy_columns(levels.values(), surface) if levels else [names[1]]
    # A terminal bracket can be a legacy member caption. An explicit
    # level population or a typed member path needs a declared level.
    if tail and (tail[0].kind == "key" or tail[0].text.casefold() in {"members", "allmembers"}):
        raise ValueError("Unknown hierarchy level")
    return _hierarchy_columns(levels.values(), surface) if levels else [names[1]]


def _hierarchy_columns(columns, surface: NamedSetSurface) -> list[str]:
    resolved = list(columns)
    # The SQL namespace gives explicitly named fields precedence over a
    # virtual level. Such a projection cannot prove the requested MDX level.
    if any(name.lower() in surface.dimensions or name.lower() in surface.measures for name in resolved):
        raise ValueError("Ambiguous hierarchy level")
    return resolved
