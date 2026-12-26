"""Persisted identities shared by the two deployed @-object namespaces."""

from uuid import UUID

from shared.named_object_names import named_query_name, reference_key, validate_deployed_set_name
from src.ir.logical_query import DeployedSnapshotUnavailableError


class InvalidNamedObjectNamespace(DeployedSnapshotUnavailableError):
    """The catalogue cannot decide which deployed identity a reference denotes."""


def validate_deployed_ids(rows: list[dict], family: str) -> None:
    """Live publication checks must be able to identify each saved row uniquely."""
    seen: set[str] = set()
    for row in rows:
        value = row.get("id")
        try:
            valid = isinstance(value, str) and str(UUID(value)) == value
        except ValueError:
            valid = False
        if not valid or value in seen:
            raise InvalidNamedObjectNamespace(
                f"Invalid or duplicate id in deployed {family}. Repair and redeploy the model."
            )
        seen.add(value)


def namespace_key(name: object, family: str, existing: dict, *, list_type: str = "") -> str:
    try:
        if not isinstance(name, str):
            raise ValueError
        if family == "named_queries":
            named_query_name(name)
        else:
            validate_deployed_set_name(name, list_type)
    except ValueError as exc:
        raise InvalidNamedObjectNamespace(
            f"Invalid name in deployed {family}. Repair and redeploy the model."
        ) from exc
    key = reference_key(name)
    if key in existing:
        raise InvalidNamedObjectNamespace(
            f"Deployed snapshot contains duplicate {family} key '{key}'. Repair and redeploy the model."
        )
    return key
