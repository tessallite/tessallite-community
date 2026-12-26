"""Named Query source compilation without refresh lifecycle dependencies."""
from __future__ import annotations

from shared.config.settings import get_settings
from shared.governed_router import explain_source_query
from shared.named_query.population_contract import (
    NQ_CANONICAL_DIALECT, NQ_CANONICAL_FORCE_ROUTE,
    NQ_CANONICAL_INCLUDE_HIDDEN, NQ_CANONICAL_PROTOCOL,
)
from shared.source_snapshot import SourceMoment


class NamedQueryRowSecurityLeakError(ValueError):
    """The model has a row-security rule applying to the refresh identity."""


class NamedQueryRouteRefusedError(ValueError):
    """The router's explain chose a route other than the canonical source route.

    Bug-10532: callers decide by ``route_type``, never by the message text.
    """

    def __init__(self, message: str, *, route_type: object) -> None:
        super().__init__(message)
        self.route_type = route_type


async def compile_named_query_sql(
    model_id: object,
    definition_sql: str,
    bearer_token: str,
    *,
    router_url: str | None = None,
    canonical_sql: bool = False,
    include_hidden: bool | None = None,
    fact_group_id: str | None = None,
    return_data: bool = False,
    historical_read_as_of: SourceMoment | None = None,
) -> str | dict:
    """Compile the definition to the source dialect via the router /explain.

    NQ-2/Bug-9161: the body is the CANONICAL NQ population compile body from
    ``shared/named_query/population_contract`` — force_route="source",
    protocol="jdbc", dialect="postgres", include_hidden=False, no session
    vars, no caption dimensions — so the build compiles EXACTLY the same input
    the serve path's live helper compiles. An aggregate build alone passes
    ``include_hidden=True``: it is Tessallite's own work and names hidden
    source columns (Bug-11708). ``route_type`` MUST be "source"
    (load-bearing): the canonical population is the definition-scoped semantic
    closure, never an aggregate/pocket serve and never the raw LEFT-forced
    detail route.

    Fail closed on any applied row-security rule (the refresh identity is
    unfiltered; a wildcard rule wrapping the SELECT would cache a filtered
    slice served to every reader — the pocket F-005-06 rule).
    """
    body = {
        "model_id": str(model_id),
        "raw_query": definition_sql,
        "protocol": NQ_CANONICAL_PROTOCOL,
        "dialect": NQ_CANONICAL_DIALECT,
        "include_hidden": (
            NQ_CANONICAL_INCLUDE_HIDDEN if include_hidden is None else include_hidden
        ),
        "force_route": NQ_CANONICAL_FORCE_ROUTE,
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
    if canonical_sql:
        # Bug-10330: aggregate builds take canonical PostgreSQL and translate it
        # once when sending it to a database; Named Queries keep the source SQL.
        body["canonical_sql"] = True
    elif historical_read_as_of is not None:
        body.update(historical_read_as_of.compile_fields())
    return await explain_source_query(
        body, bearer_token,
        router_url=router_url if router_url is not None else get_settings().QUERY_ROUTER_URL,
        route_error=_route_refused,
        security_error=NamedQueryRowSecurityLeakError(
            "Named Query refresh aborted: the model has a row-security "
            "rule that applies to the refresh service identity, so "
            "materialising would cache a row-filtered slice served to "
            "every reader. Scope the rule to specific roles so refresh "
            "can run under the unfiltered service identity."
        ),
        check_route_first=True,
        return_data=return_data,
    )


def _route_refused(route_type: object) -> NamedQueryRouteRefusedError:
    return NamedQueryRouteRefusedError(
        f"Query router explain returned route_type="
        f"{route_type!r}; the Named Query canonical "
        f"population requires the {NQ_CANONICAL_FORCE_ROUTE!r} route "
        f"(force_route is pinned to it, so this is a load-bearing "
        f"invariant).",
        route_type=route_type,
    )
