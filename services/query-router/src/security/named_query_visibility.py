"""Which Named Queries a persona may see (Bug-9186, audit rows A14/A15/A17).

SQL generation rule 4 says a derivation is visible to a persona **if and only
if it binds over that persona's model query**. A Named Query definition IS a
query over the model, so the bind test needs no probe to be synthesised: the
deployed ``definition_sql`` is submitted to the router's own persona-scoped
plan path and the verdict is whether that path accepts it.

What this replaces: ``shared/named_query/persona_scope.py``'s identifier scan,
which compared the names a definition MENTIONS against the dimension names a
persona filter had already hidden. That rule could not see a restricted
MEASURE, a column-level-security tag or a persona default filter, so a Named
Query aggregating a measure outside the persona's allow-list was advertised on
every catalogue and then refused at execute time -- the catalogue and the
executor disagreeing, which is exactly what rule 4 forbids.

The call site of the "equivalent by construction" re-entry is
``api/routes.py::_handle_explain``, in-process: it parses, binds, applies
``enforce_persona_gate`` (allow-lists, hierarchy levels, measure backing
columns), merges the persona's default filters and routes through
``route_query`` (column-level security, row-security compilation) WITHOUT
executing anything. No exception is the bind; any refusal is not.

Only a positive verdict advertises a Named Query. An empty or refused
definition is withheld. Infrastructure failures from the probe propagate
to the catalogue caller.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

__all__ = [
    "named_query_definition_sql",
    "bind_named_object_projections",
]


def named_query_definition_sql(nq: Any) -> str:
    """The deployed definition of *nq*, or ``""`` when it carries none.

    Accepts both the snapshot dict shape and the resolver's dataclass, because
    the catalogue route and the deployed-snapshot readers hold different ones.
    """
    if isinstance(nq, dict):
        value = nq.get("definition_sql")
    else:
        value = getattr(nq, "definition_sql", None)
    return str(value or "").strip()


async def bind_named_object_projections(
    definitions: list[Any],
    *,
    probe: Callable[[str], Awaitable[tuple[str, ...] | None]],
) -> dict[str, tuple[str, ...]]:
    """Index successful governed binds by the deployed object's lowercase name.

    The probe returns the bound star projection, or an empty tuple when an
    explicit projection binds. A refusal returns None.
    """
    projections: dict[str, tuple[str, ...]] = {}
    for nq in definitions:
        name = str(
            (nq.get("name") if isinstance(nq, dict) else getattr(nq, "name", ""))
            or ""
        ).strip()
        if not name:
            continue
        definition = named_query_definition_sql(nq)
        if not definition:
            logger.info(
                "Bug-9186: Named Query %r carries no deployed definition; "
                "withholding it from the catalogue (fail closed).", name,
            )
            continue
        projection = await probe(definition)
        if projection is not None:
            projections[name.lower()] = projection
    return projections
