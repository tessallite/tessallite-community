"""Test-only HTTP process for recording and binding workload against a disposable DB.

Run from the query-router directory. The integration fixture owns the process
and port; the explicit versioning database is the only database it can open.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import os
import sys
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

import pytest  # noqa: F401 -- marks this child as a testing process for Settings
import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser
from shared.security.predicate_compiler import Principal
from shared.tests.workload_fixtures import workload_test_account_id
from shared.workload_binding import WorkloadCaller
from src.api import workload_binding
from src.ir.logical_query import BoundQuery, RouteDecision
from src.logging.query_logger import log_query, log_query_miss
from src.parsing.sql_parser import parse_sql_to_ir


class _MissSubject(BaseModel):
    user_identity: str
    role: str


class _MissRecording(BaseModel):
    model_id: UUID
    version_id: UUID
    deploy_epoch: int
    persona_id: UUID
    fact_group_id: UUID | None = None
    measure: Literal["margin", "revenue"]
    subjects: list[_MissSubject]


async def tenant_db(tenant_id):
    if not tenant_id.startswith("phase1decl_"):
        raise ValueError("Disposable fixture tenant required")
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": tenant_id + "_meta"}})
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def record_misses(tenant_id: str, recording: _MissRecording) -> list[dict[str, str]]:
    """Use the production logger with an independent session per occurrence."""
    fingerprints = []
    for subject in recording.subjects:
        async with aclosing(tenant_db(tenant_id)) as sessions:
            db = await anext(sessions)
            logical = parse_sql_to_ir(
                f"SELECT SUM({recording.measure}) FROM sales", recording.model_id, protocol="jdbc",
            )
            if recording.fact_group_id is not None:
                logical.composed_fact_group_id = str(recording.fact_group_id)
            bound = BoundQuery(
                logical_query=logical,
                model=SimpleNamespace(id=recording.model_id, deployed_version_id=recording.version_id,
                                      deploy_epoch=recording.deploy_epoch),
                resolved_dimensions=[], resolved_measures=[SimpleNamespace(name=recording.measure)],
                resolved_filters=[], workload_principal=Principal(
                    user_identity=subject.user_identity, roles=frozenset({subject.role}),
                ),
                workload_caller=WorkloadCaller.from_user(CurrentUser(
                    user_id=subject.user_identity, email=subject.user_identity, tenant_id=tenant_id,
                    role="viewer", roles=[subject.role], account_id=workload_test_account_id(subject.user_identity),
                )),
            )
            log = await log_query(
                db, bound, RouteDecision("source", "SELECT 1", "grain_missing"),
                persona_id=recording.persona_id, execution_ms=1, rows_returned=1, bytes_processed=0,
            )
            await log_query_miss(db, bound, "grain_missing", persona_id=recording.persona_id,
                                 observed_at=log.created_at, query_log_id=log.id)
            fingerprints.append({"legacy": logical.query_fingerprint, "fresh": log.query_fingerprint})
    return fingerprints


if __name__ == "__main__":
    workload_binding.get_tenant_db = tenant_db
    app = FastAPI()

    @app.middleware("http")
    async def slow_test_peer(request, call_next):
        await asyncio.sleep(float(os.environ.get("TESSALLITE_WORKLOAD_BIND_DELAY_SECONDS", "0")))
        return await call_next(request)

    app.include_router(workload_binding.router, prefix="/api/v1")
    app.post("/_test/{tenant_id}/record-misses")(record_misses)
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), lifespan="off", access_log=False)
