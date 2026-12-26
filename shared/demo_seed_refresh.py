"""Refresh statistics and verify scheduler rebuilds before publishing the demo."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from uuid import UUID

import httpx

from shared.demo_seed_runtime import run_seed


class AggregateRebuildIncomplete(RuntimeError):
    """The scheduler has not established a successful terminal outcome."""


class AggregateRebuildFailed(RuntimeError):
    """A required aggregate build failed."""


def _identity(value: str) -> str:
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise AggregateRebuildIncomplete


async def _wait_for_runs(client, model_url, headers, outstanding):
    while outstanding:
        for aggregate_id, expected in list(outstanding.items()):
            response = await client.get(
                f"{model_url}/aggregates/{aggregate_id}/refresh/runs", headers=headers,
            )
            response.raise_for_status()
            runs = response.json()
            if not isinstance(runs, list):
                raise AggregateRebuildIncomplete
            found = False
            for run in runs:
                if not isinstance(run, dict) or run.get("aggregate_definition_id") != aggregate_id:
                    raise AggregateRebuildIncomplete
                if _identity(run.get("id")) != expected:
                    continue
                if found:
                    raise AggregateRebuildIncomplete
                found = True
                status = run.get("status")
                if status == "failed":
                    raise AggregateRebuildFailed
                if status not in ("running", "completed"):
                    raise AggregateRebuildIncomplete
                if status == "completed":
                    del outstanding[aggregate_id]
        if outstanding:
            await asyncio.sleep(1)


async def verify_rebuild(client, payload, service_url, project_id, model_id, headers):
    if not isinstance(payload, dict) or payload.get("model_id") != str(model_id):
        raise AggregateRebuildIncomplete
    for name in ("rebuilt", "failed", "skipped"):
        if type(payload.get(name)) is not int or payload[name] < 0:
            raise AggregateRebuildIncomplete
    if payload["failed"]:
        raise AggregateRebuildFailed
    skipped = payload.get("skipped_run_ids", {})
    if not isinstance(skipped, dict) or len(skipped) != payload["skipped"]:
        raise AggregateRebuildIncomplete
    if not skipped:
        return
    outstanding = {
        _identity(key): _identity(value)
        for key, value in skipped.items()
    }
    if len(set(outstanding.values())) != len(outstanding):
        raise AggregateRebuildIncomplete
    model_url = (
        f"{service_url.rstrip('/')}/api/v1/projects/{_identity(str(project_id))}"
        f"/models/{_identity(str(model_id))}"
    )
    try:
        await asyncio.wait_for(
            _wait_for_runs(client, model_url, headers, outstanding), timeout=client.timeout.read,
        )
    except asyncio.TimeoutError:
        raise AggregateRebuildIncomplete from None


async def refresh_statistics(client, model_url, optimizer_url, project_id, headers):
    """Measure every source of the seeded models, so the optimizer can plan aggregates.

    The seed bundle carries no measurements: they would describe another deployment.
    """
    async def call(method, url):
        response = await client.request(method, url, headers=headers)
        response.raise_for_status()
        return response.json()

    models_url = f"{model_url.rstrip('/')}/api/v1/projects/{project_id}/models"
    for model in await call("GET", models_url):
        for source in await call("GET", f"{models_url}/{model['id']}/sources"):
            await call("POST", f"{optimizer_url.rstrip('/')}/api/v1/sources/{source['id']}/statistics/refresh")
        print(f"[seed-demo] statistics refreshed for {model['slug']}")


async def _refresh_local():
    async with httpx.AsyncClient(timeout=600.0) as client:
        await refresh_statistics(
            client, os.environ["MODEL_SERVICE_URL"], os.environ["OPTIMIZER_URL"],
            sys.argv[1], {"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]},
        )


async def _verify_local():
    async with httpx.AsyncClient(timeout=180.0) as client:
        await verify_rebuild(
            client, json.load(sys.stdin), os.environ["MODEL_SERVICE_URL"],
            sys.argv[1], sys.argv[2], {"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]},
        )


if __name__ == "__main__":
    # With a model: verify its rebuild. With the project alone: refresh its statistics.
    run_seed(lambda: asyncio.run(_verify_local() if len(sys.argv) > 2 else _refresh_local()))
