"""Persona visibility for named sets and Tessallite Named Lists.

Bug-9877 / audit rows A18, A19, A20, A39. SQL generation rule 4 says a
derivation is visible to a persona **if and only if it binds over that
persona's model query**, and that visibility must follow from binding rather
than from a separate check on model metadata.

What this module replaces: a bracket-token regex over the stored MDX that
compared only DIMENSION names against ``included_dimension_ids``, ignored the
ranking/filter MEASURE inside ``TopCount(...)`` / ``Filter(...)`` entirely, and
left any token it could not resolve VISIBLE (fail-open).

How it decides now — the "equivalent by construction" shape of the rule:

1. ``shared.semantic.named_set_binding`` says which model dimensions and
   measures the definition references (the SQL list definition or the MDX expression).
2. Every candidate is resolved against the model's real dimensions/measures
   here. A candidate that resolves to neither hides the set — fail CLOSED.
3. The model-service sends a reference probe for MDX and fixed memberships,
   or the normalized saved query for a published calculated SQL list, to the
   query router's explain path with the caller's ``persona_id``. Explain parses, binds, applies
   ``enforce_persona_gate`` (allow-lists, hierarchy levels, measure backing
   columns), merges persona default filters and routes through ``route_query``
   (column-level security, row-security compilation) without executing
   anything. A deployed request needs a binding verdict for its pinned
   version. Reference lookups withhold individually unproved definitions
   and check deployment authority for the whole request.

Because Discover (``MDSCHEMA_SETS``), Execute-time inlining and the member
preview all consult this one verdict, the catalogue and the executor cannot
disagree.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from shared.config.settings import get_settings
from shared.db.models import Dimension, Measure
from shared.middleware.internal_bypass import internal_request_headers
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
from shared.semantic.mdx_set_hierarchies import result_hierarchies
from shared.semantic.hierarchy_resolver import load_hierarchy_level_dimensions
from shared.semantic.ts_mdx_parser import MDXParserUnavailableError as MDXParserUnavailableError
from shared.semantic.named_set_binding import (  # noqa: F401 - re-exported
    NamedSetSurface,
    aggregate_expression,
    build_binding_probe_sql,
    build_probe_for_named_set,
    extract_named_set_references,
)
from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER, deadline_timeout, lookup_deadline
from src.api.named_set_preparation import prepare_named_set_probe

log = logging.getLogger(__name__)
_settings = get_settings()


# Bug-9494: the probe construction is shared with the query-router's
# ``/named-objects`` catalogue, so both reach the same verdict from one rule.
_agg_expr = aggregate_expression


class ModelSurface(NamedSetSurface):
    """The model's dimension and measure names, resolved once per request.

    Built once and passed to every set so a list of N sets costs one pair of
    queries, not N (the N+1 fix Bug-7255 made for the old scan is preserved).
    """

    __slots__ = ()

    @classmethod
    async def load(cls, db: Any, model_id: UUID) -> "ModelSurface":
        dim_rows = await db.execute(
            select(Dimension.name).where(Dimension.model_id == model_id)
        )
        dimensions = {name.lower(): name for (name,) in dim_rows.all()}
        meas_rows = await db.execute(
            select(Measure.name, Measure.default_agg).where(
                Measure.model_id == model_id
            )
        )
        measures = {
            name.lower(): (name, agg or "sum") for name, agg in meas_rows.all()
        }
        return cls(dimensions, measures, await load_hierarchy_level_dimensions(model_id, db))


async def probe_binds(
    *, model_id: UUID, sql: str, persona_id: str | None, bearer: str, timeout_s: float = 15.0,
    fact_group_id: str | None = None, model_fact_groups: dict | None = None, model_personas: dict | None = None,
    client_kind: str | None = None,
    expected_deployed_version_id: str | None = None,
) -> bool:
    """Ask the query-router whether *sql* binds for *persona_id*.

    Call site of the rule-4 "equivalent by construction" re-entry:
    ``POST /api/v1/explain``. Parse, bind, persona gate, default filters,
    column-level security and row-security compilation all run there; nothing
    is executed. Version-pinned probes require an authoritative verdict and
    propagate deployment conflicts to the caller.
    """
    if expected_deployed_version_id is not None:
        # The deployed definition and its field names came from one version.
        # A deployment between requests must not bind them against another.
        (verdict,) = await probe_binds_batch(
            model_id=model_id, statements=[sql], persona_id=persona_id, bearer=bearer,
            timeout_s=timeout_s, fact_group_id=fact_group_id,
            model_fact_groups=model_fact_groups, model_personas=model_personas,
            client_kind=client_kind, expected_deployed_version_id=expected_deployed_version_id,
            require_verdicts=True,
        )
        return verdict
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/explain"
    body = {
        "model_id": str(model_id),
        "raw_query": sql,
        "protocol": "jdbc",
        "persona_id": persona_id,
    }
    body.update({k: v for k, v in dict(fact_group_id=fact_group_id, model_fact_groups=model_fact_groups, model_personas=model_personas).items() if v})
    headers = {
        "Authorization": f"Bearer {bearer}",
        NAMED_SET_DEADLINE_HEADER: str(lookup_deadline(timeout_s)),
    }
    if client_kind == "kpi":
        body["client_kind"] = client_kind
        headers.update(internal_request_headers())
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                url, json=body, headers=headers,
            )
    except Exception as exc:
        # Fail CLOSED: a visibility decision that cannot be proven is not made
        # in the caller's favour. Logged loudly because "every set disappeared"
        # must be diagnosable.
        log.error(
            "Named-set bind probe could not reach the query-router for model "
            "%s persona %s; hiding the set (Bug-9877): %s",
            model_id, persona_id, exc,
        )
        return False
    if 200 <= resp.status_code < 300:
        return True
    log.debug(
        "Named-set bind probe refused for model %s persona %s: HTTP %s",
        model_id, persona_id, resp.status_code,
    )
    return False


async def probe_binds_batch(
    *, model_id: UUID, statements: list[str], persona_id: str | None,
    bearer: str, timeout_s: float = 30.0,
    fact_group_id: str | None = None, model_fact_groups: dict | None = None, model_personas: dict | None = None,
    require_verdicts: bool = False, expected_deployed_version_id: str | None = None,
    measure_filters: list[dict] | None = None,
    client_kind: str | None = None,
    saved_item: bool = False,
    withhold_unavailable_statements: bool = False,
    deadline: float | None = None,
) -> list[bool]:
    """Transport independent explain probes with an optional strict envelope.

    Reference lookup establishes authority before calling here. It discloses
    only positive verdicts, including when an individual probe cannot finish.
    """
    if not statements:
        return []
    headers = {
        "Authorization": f"Bearer {bearer}",
        NAMED_SET_DEADLINE_HEADER: str(deadline if deadline is not None else lookup_deadline(timeout_s)),
    }
    if client_kind == "kpi":
        headers.update(internal_request_headers())

    async def ask(client: httpx.AsyncClient, queries: list[str], *, strict: bool) -> list[bool]:
        try:
            response = await client.post(
                f"{_settings.QUERY_ROUTER_URL}/api/v1/explain/batch",
                json={"model_id": str(model_id), "persona_id": persona_id,
                      "statements": queries,
                      **({"measure_filters": measure_filters} if measure_filters else {}),
                      **({"client_kind": client_kind} if client_kind == "kpi" else {}),
                      **({"require_verdicts": True} if strict else {}),
                      **({"saved_item": True} if saved_item else {}),
                      **({"expected_deployed_version_id": expected_deployed_version_id}
                         if expected_deployed_version_id else {}),
                      **{k: v for k, v in dict(fact_group_id=fact_group_id, model_fact_groups=model_fact_groups, model_personas=model_personas).items() if v}},
                headers=headers,
            )
            if response.status_code == 409 and require_verdicts and expected_deployed_version_id:
                raise HTTPException(
                    status_code=409,
                    detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL,
                )
            if response.status_code == 409 and strict:
                # The router's own reason, such as a model that was never deployed.
                raise HTTPException(status_code=409, detail=response.json()["detail"])
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Unexpected governed compatibility status")
            payload = response.json()
            verdicts = payload.get("verdicts")
            if ((saved_item and payload.get("saved_item") is not True)
                    or not isinstance(verdicts, list) or len(verdicts) != len(queries)
                    or not all(isinstance(verdict, bool) for verdict in verdicts)):
                raise ValueError("Invalid governed compatibility response")
            return verdicts
        except HTTPException:
            raise
        except Exception as exc:
            if strict:
                raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc
            log.warning("Batch bind probe failed for model %s persona %s: %s",
                        model_id, persona_id, exc)
            return [False] * len(queries)

    if deadline is not None and time.time() >= deadline:
        return [False] * len(statements)
    async with httpx.AsyncClient(timeout=timeout_s if deadline is None else None) as client:
        if not withhold_unavailable_statements:
            return await ask(client, statements, strict=require_verdicts)

        async def bind(sql: str) -> bool:
            try:
                async with deadline_timeout(deadline):
                    (verdict,) = await ask(client, [sql], strict=False)
                    return verdict
            except TimeoutError:
                log.warning("Named-set binding timed out for model %s persona %s", model_id, persona_id)
                return False

        # Each call gets a separate router session. One slow definition must
        # neither consume another definition's slot nor erase its proof.
        results = await asyncio.gather(*(bind(sql) for sql in statements), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return [result is True for result in results]


async def named_set_binds_for_persona(
    ns: Any,
    *,
    model_id: UUID,
    model_slug: str,
    surface: NamedSetSurface,
    persona: Any | None,
    bearer: str,
    query_scope: dict | None = None,
    expected_deployed_version_id: str | None = None,
    expanded_expression: str | None = None,
    resolved_hierarchies: list[str] | None = None,
    saved_sql: str | None = None,
) -> bool:
    """Bind over the caller's model query, including the default persona."""
    persona_id = str(persona.id) if persona else None
    prepared = prepare_named_set_probe(
        ns, model_slug=model_slug, surface=surface,
        expanded_expression=expanded_expression, saved_sql=saved_sql,
    )
    if prepared is None:
        return False
    sql, mdx_expression = prepared
    verdict = await probe_binds(
        model_id=model_id, sql=sql, persona_id=persona_id, bearer=bearer,
        **({"expected_deployed_version_id": expected_deployed_version_id}
           if expected_deployed_version_id else {}),
        **{k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v},
    )
    if verdict and resolved_hierarchies is not None and mdx_expression is not None:
        resolved_hierarchies.extend(result_hierarchies(mdx_expression))
    return verdict
