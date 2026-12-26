"""Read the hierarchies of the members an MDX set returns."""
from __future__ import annotations

from collections.abc import Iterable, Iterator

from .ts_mdx_parser import MdxNode, parse_mdx_expression


_FIRST_SET_ARGUMENT = frozenset({
    "addcalculatedmembers", "ancestor", "ancestors", "ascendants", "bottomcount",
    "bottompercent", "bottomsum", "descendants", "distinct", "drilldownlevel",
    "drilldownmember", "drilluplevel", "drillupmember", "except", "exists", "filter",
    "head", "hierarchize", "intersect", "item", "lag", "lead", "nonempty", "order",
    "subset", "tail", "toggledrillstate", "topcount", "toppercent", "topsum",
})


def _result_references(nodes: Iterable[MdxNode]) -> Iterator[MdxNode]:
    for node in nodes:
        if node.kind == "ref":
            yield node
        elif node.kind in {"set", "group"}:
            yield from _result_references(node.items)
        elif node.kind == "access":
            yield from _result_references(node.items[:1])
        elif node.kind == "call":
            name = node.name.casefold()
            args = node.args()
            if name in _FIRST_SET_ARGUMENT:
                result_args = args[:1]
            elif name in {"crossjoin", "union"}:
                result_args = args
            elif name == "generate":
                result_args = args[1:2]
            elif name in {"extract", "iif"}:
                result_args = args[1:]
            elif name in {"strtoset", "strtomember", "strtotuple"} and args[0] and args[0][0].kind == "string":
                parsed = parse_mdx_expression(args[0][0].text[1:-1])
                result_args = [parsed.nodes] if not parsed.has_error else []
            else:
                continue
            for arg in result_args:
                yield from _result_references(arg)


def result_hierarchies(expression: str) -> list[str]:
    """Return hierarchy names in result order, omitting evaluation-only inputs."""
    try:
        parsed = parse_mdx_expression(expression)
        if parsed.has_error:
            return []
        names: dict[tuple[str, str], str] = {}
        for ref in _result_references(parsed.nodes):
            if len(ref.segments) < 2:
                continue
            dim, hierarchy = ref.segments[:2]
            if dim.kind == hierarchy.kind == "name" and dim.text.casefold() != "measures":
                key = (dim.text.casefold(), hierarchy.text.casefold())
                names.setdefault(key, ".".join(
                    "[" + segment.text.replace("]", "]]") + "]" for segment in (dim, hierarchy)
                ))
        return list(names.values())
    except RecursionError:
        return []
