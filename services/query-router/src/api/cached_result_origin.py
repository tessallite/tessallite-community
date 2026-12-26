"""Preserve the origin and generation evidence of a cached result."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.api.field_compatibility import _uuid_or_none
from src.receipts import source_observation_kind

if TYPE_CHECKING:
    from src.api.query_contracts import ExecuteResponse, ResultFreshness


def _build_receipt_origin_evidence(
    *,
    receipt_id: Any,
    route_type: str,
    aggregate_id: Any,
    pocket_id: Any,
    chosen_source: Any,
    freshness: "ResultFreshness | None",
    step_id: Any,
    admitted_generation: Any = None,
    executed_source_kind: str | None = None,
) -> dict[str, Any]:
    """Capture safe origin evidence for a response that may be cached.

    The durable receipt already stores the full canonical source observation
    for the live execution. A cache entry cannot safely depend on that
    database read at serve time, so retain the stable source identity, the
    admitted materialisation generation, and the original durable step
    locator alongside the receipt locator. No SQL, result rows, connection
    configuration, or UI trace ``data`` enters this copy. Ordinary execution
    has one step; a composed answer may add child-step references.
    """
    source_id = _uuid_or_none(getattr(chosen_source, "id", None))
    connection_id = _uuid_or_none(
        getattr(chosen_source, "project_connection_id", None)
    )
    source_observations = []
    if source_id is not None:
        source_observations.append(
            {
                "source_id": str(source_id),
                "kind": source_observation_kind(chosen_source, executed_source_kind) or "",
                "project_connection_id": (
                    str(connection_id) if connection_id is not None else None
                ),
            }
        )
    generation = _materialization_generation_evidence_from_stamp(
        admitted_generation
    )
    receipt_uuid = _uuid_or_none(receipt_id)
    step_uuid = _uuid_or_none(step_id)
    step_references = []
    if receipt_uuid is not None and step_uuid is not None:
        step_references.append(
            {
                "step_id": str(step_uuid),
                "receipt_id": str(receipt_uuid),
                "kind": str(route_type or "source"),
                "status": "succeeded",
            }
        )
    return {
        "origin_receipt_id": str(receipt_uuid) if receipt_uuid is not None else None,
        "origin_step_references": step_references,
        "source_observations": source_observations,
        "materialization_generation": generation,
        # Freshness is a serving verdict, not a generation identity.
        "freshness": freshness.model_dump(mode="json") if freshness is not None else None,
        "route": {
            "type": str(route_type or ""),
            "aggregate_id": (
                str(_uuid_or_none(aggregate_id))
                if _uuid_or_none(aggregate_id) is not None
                else None
            ),
            "pocket_id": (
                str(_uuid_or_none(pocket_id))
                if _uuid_or_none(pocket_id) is not None
                else None
            ),
        },
}


def _materialization_generation_evidence_from_stamp(
    generation: Any,
) -> dict[str, Any] | None:
    """Serialize an admitted generation without treating freshness as one."""
    if generation is None:
        return None
    evidence = {
        "status": getattr(generation, "status", None),
        "active_refresh_run_id": getattr(generation, "active_refresh_run_id", None),
        "physical_table_name": getattr(generation, "physical_table_name", None),
        "target_schema": getattr(generation, "target_schema", None),
        "target_id": getattr(generation, "target_id", None),
    }
    if not any(value is not None for value in evidence.values()):
        return None
    return {
        key: (str(value) if value is not None else None)
        for key, value in evidence.items()
    }


def _cache_origin_is_complete(cached: "ExecuteResponse") -> bool:
    """Return whether a cached response records what served it.

    Eligibility rests on the stable source identity and, for aggregate and
    pocket answers, the admitted materialisation generation. The execution
    receipt is an internal best-effort log (owner rule, Bug-11321): its id and
    step references travel with the entry when they were written but never
    decide whether an answer is cached or re-served (Bug-13118).
    """
    origin = cached.receipt_origin
    if not isinstance(origin, dict):
        return False
    source_observations = origin.get("source_observations")
    if not isinstance(source_observations, list) or not source_observations:
        return False
    if any(
        not isinstance(observation, dict)
        or _uuid_or_none(observation.get("source_id")) is None
        for observation in source_observations
    ):
        return False
    if cached.route_type in {"aggregate", "pocket"}:
        generation = origin.get("materialization_generation")
        if not isinstance(generation, dict) or not generation.get("active_refresh_run_id"):
            return False
    return True


def _cache_origin_evidence(cached: "ExecuteResponse") -> dict[str, Any] | None:
    """Keep safe age/step evidence when a cached answer is re-served.

    The cache-hit receipt describes a new acknowledgement, not a new source
    scan. Use the explicit origin contract captured on the live response;
    trace steps remain diagnostic only. An entry that does not record what
    served it is ineligible and is treated as a cache miss.
    """
    if _cache_origin_is_complete(cached):
        return dict(cached.receipt_origin)
    return None
