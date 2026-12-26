"""Pure BigQuery client option precedence for execution and metadata reads."""
from __future__ import annotations


def bigquery_project(credentials: dict, config: dict, service_account: dict) -> str | None:
    return (
        (config or {}).get("project_id")
        or (credentials or {}).get("project_id")
        or (service_account or {}).get("project_id")
    )


def bigquery_location(credentials: dict, config: dict) -> str | None:
    return (config or {}).get("location") or (credentials or {}).get("location") or None
