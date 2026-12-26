"""The aggregate replacement contract shared by the optimizer and capacity management."""
from collections.abc import Mapping
from typing import Any

from shared.artifact_version_gate import artifact_built_for_current, serving_pair
from shared.materialization import status


def automatic_replacement_allowed(aggregate: Any) -> bool:
    return not getattr(aggregate, "protected", False) and getattr(aggregate, "creation_reason", None) != "manual"


def replacement_predecessor_ids(payload: Mapping[str, Any], successor_id: Any) -> tuple[str, ...]:
    if not isinstance(payload, Mapping):
        return ()
    replaces = payload.get("replaces")
    if not isinstance(replaces, list):
        return ()
    return tuple(sorted({str(value) for value in replaces} - {str(successor_id)}))


def serves_deployed_version(artifact: Any, model_id: Any, version_id: Any, epoch: Any) -> bool:
    """A built aggregate of ``model_id`` that can serve the deployed version now.

    The build is complete and fresh, and no invalid reason is recorded (the
    router treats a recorded reason as stale).
    """
    return (
        artifact is not None
        and str(getattr(artifact, "model_id", None)) == str(model_id)
        and getattr(artifact, "status", None) == status.FRESH
        and not getattr(artifact, "is_stale", False)
        and not getattr(artifact, "invalid_reason", None)
        and getattr(artifact, "refresh_prior_status", None) is None
        and getattr(artifact, "last_refreshed_at", None) is not None
        and artifact_built_for_current(*serving_pair(artifact), version_id, epoch)
    )
