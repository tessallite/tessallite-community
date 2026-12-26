"""Governed materialization request transport and response proofs."""
from __future__ import annotations

from typing import Callable

import httpx

from shared.config.settings import get_settings


async def explain_source_query(
    body: dict,
    bearer_token: str,
    *,
    router_url: str,
    route_error: Callable[[object], ValueError],
    security_error: ValueError | None,
    check_route_first: bool = False,
    return_data: bool = False,
) -> str | dict:
    """Compile through the router, preserving the caller's refusal policy."""
    async with httpx.AsyncClient(timeout=get_settings().GOVERNED_MAINTENANCE_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{router_url}/api/v1/explain", json=body,
            headers={"Authorization": f"Bearer {bearer_token}"},
        )
        if response.status_code >= 400:
            try:
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if not isinstance(detail, str) or not detail:
                    detail = response.text
            except Exception:
                detail = response.text or f"Query router returned HTTP {response.status_code}"
            raise ValueError(f"Query router explain failed: {detail}")
        data = response.json()

        if check_route_first and data.get("route_type") != "source":
            raise route_error(data.get("route_type"))
        rewritten = data.get("rewritten_query")
        if not rewritten:
            raise ValueError("Query router returned empty rewritten_query")
        if security_error is not None and data.get("security_rules_applied"):
            raise security_error
        if not check_route_first and data.get("route_type") != "source":
            raise route_error(data.get("route_type"))
        return data if return_data else rewritten


async def execute_maintenance_query(
    model_id: object, sql: str, bearer_token: str, *, router_url: str,
    fact_group_id: object | None = None,
) -> tuple[list[dict], list]:
    """Run a maintenance count through the governed owner (Bug-13032)."""
    from shared.security.execute_contract import execute_response_denied_all

    body = {
        "model_id": str(model_id), "raw_query": sql, "protocol": "jdbc",
        "dialect": "postgres", "client_kind": "maintenance", "force_route": "source",
    }
    if fact_group_id is not None:
        body["fact_group_id"] = str(fact_group_id)
    async with httpx.AsyncClient(timeout=get_settings().GOVERNED_MAINTENANCE_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{router_url}/api/v1/execute", json=body,
            headers={"Authorization": f"Bearer {bearer_token}"},
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or execute_response_denied_all(payload):
        raise ValueError("Pocket row count is unavailable under the effective security policy")
    rows = payload.get("rows")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Pocket row count returned no valid rows")
    return rows, payload.get("columns") or []
