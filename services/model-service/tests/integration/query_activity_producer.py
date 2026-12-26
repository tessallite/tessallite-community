"""Drive the query-router writer in its own service import namespace."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "query-router"))
# A child process does not inherit pytest's pythonpath, so `shared` needs the
# tessallite root; it goes after query-router so `src` stays the router's.
sys.path.insert(1, str(Path(__file__).resolve().parents[4]))

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth.middleware import CurrentUser, _build_user_from_payload, get_current_user
from shared.db.models import Model
from src.api import composed_delegation, headless, plugin, query_execution, query_success_log, routed_execution, routes
from src.api.governed_query import GovernedPreparationError
from src.ir.logical_query import BoundQuery, LogicalQuery, RouteDecision
from src.logging import query_logger
from src.security import persona_gate


async def produce(schema: str, model_id: str, viewer_id: str, viewer_account_id: str, mode: str = "human"):
    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"],
        connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    actor = CurrentUser("administrator", "activity-test", "admin@example.test", "tenant_admin", account_id=uuid4())

    async def database(_tenant_id):
        async with factory() as db:
            yield db

    async def no_persona(*args, **kwargs):
        return None

    async def execute(body, db, *, user_identity, principal, current_user, **kwargs):
        # Only execution is substituted. The authenticated route, simulation,
        # logger, PostgreSQL commit and downstream history API remain real.
        assert principal.user_identity == user_identity
        assert current_user.email == user_identity
        if body.raw_query == "SELECT refused_before_binding":
            raise HTTPException(422, "binding refused")
        bound = BoundQuery(
            logical_query=LogicalQuery(model_id=model_id, raw_query=body.raw_query,
                protocol=body.protocol, query_fingerprint="activity",
                requested_measures=[], requested_dimensions=[], filters=[], grain=[],
                order_by=[], limit=None, offset=None),
            model=await db.get(Model, UUID(model_id)), resolved_measures=[],
            resolved_dimensions=[], resolved_filters=[],
        )
        decision = RouteDecision("source", "SELECT private_source", "source execution")
        if body.raw_query == "SELECT simulated_failure":
            await query_logger.log_query_failure(db, bound, decision, 1,
                user_identity=user_identity, error_type="source_error", error_detail="source refused")
            exc = HTTPException(400, "source refused")
            exc._tessallite_failure_logged = True
            raise exc
        await query_logger.log_query(db, bound, decision, 1, 1, 0, user_identity=user_identity)
        return routes.ExecuteResponse(rows=[{"value": 1}], columns=["value"],
            route_type="source", aggregate_id=None, execution_ms=1,
            bytes_processed=0, rows_returned=1)

    routes._owner_db_session.get_tenant_db = database
    persona_gate.resolve_execution_persona = no_persona
    query_execution._handle_execute = execute
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: actor
    try:
        if mode == "embed":
            async with factory() as db:
                project_id = str((await db.get(Model, UUID(model_id))).project_id)
            configure_structured_routes(app, database, no_persona)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"X-Tessallite-Simulate-Principal": "alice@example.test",
                       "X-Tessallite-Simulate-Roles": "viewer"}
            for sql, code in (("SELECT simulated_success", 200), ("SELECT simulated_failure", 400),
                              ("SELECT refused_before_binding", 422)):
                response = await client.post("/api/v1/execute", headers=headers,
                    json={"model_id": model_id, "raw_query": sql, "protocol": "jdbc"})
                assert response.status_code == code, response.text
            # A later ordinary request must not inherit the administrator's
            # attribution from this process's prior simulated requests.
            actor = CurrentUser(viewer_id, "activity-test", "alice@example.test", "viewer", account_id=UUID(viewer_account_id))
            response = await client.post("/api/v1/execute", json={"model_id": model_id,
                "raw_query": "SELECT own_activity", "protocol": "jdbc"})
            assert response.status_code == 200, response.text
            if mode == "embed":
                for token_id in ("original", "renewed"):
                    actor = _build_user_from_payload({
                        "sub": "alice@example.test", "tenant_id": "activity-test", "aud": "embed",
                        "jti": token_id, "capabilities": ["query"], "model_ids": [model_id],
                    })
                    for sql, code in (("SELECT embedded_success", 200),
                                      ("SELECT simulated_failure", 400),
                                      ("SELECT refused_before_binding", 422)):
                        response = await client.post("/api/v1/execute", json={
                            "model_id": model_id, "raw_query": sql, "protocol": "jdbc",
                        })
                        assert response.status_code == code, response.text
                    for path in ("/api/v1/headless/query", "/api/v1/plugin/execute"):
                        for measure, code in (("revenue", 200), ("source_failure", 400),
                                              ("unknown_measure", 422)):
                            response = await client.post(path, json={
                                "project_id": project_id, "model_id": model_id, "measures": [measure],
                            })
                            assert response.status_code == code, response.text
                # Embed display attribution must be cleared before the next caller.
                actor = CurrentUser(viewer_id, "activity-test", "later@example.test", "viewer", account_id=UUID(viewer_account_id))
                response = await client.post("/api/v1/execute", json={
                    "model_id": model_id, "raw_query": "SELECT later_activity", "protocol": "jdbc",
                })
                assert response.status_code == 200, response.text
    finally:
        await engine.dispose()


def configure_structured_routes(app, database, no_persona):
    """Keep the route and its observation pipeline real while supplying a test result."""
    async def no_composition(*args):
        return False

    async def prepare(query, db, *, model_id, persona, after_bind, **_):
        if query.requested_measures == ["unknown_measure"]:
            raise GovernedPreparationError("bind", HTTPException(422, "unknown measure"), None, persona)
        model = await db.get(Model, UUID(model_id))
        await db.refresh(model, ["project"])
        bound = BoundQuery(
            logical_query=query, model=model,
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
        )
        await after_bind(bound, persona)
        return SimpleNamespace(bound=bound, persona=persona, compiled_rls=None)

    async def route(*args, **kwargs):
        return RouteDecision("source", "SELECT revenue", "source execution", log_miss=False)

    async def execute_source(bound, decision, db):
        if bound.logical_query.requested_measures == ["source_failure"]:
            raise HTTPException(400, "source refused")
        return [{"revenue": 1}], 0, ["revenue"], None

    async def skip_receipt(**kwargs):
        return None

    composed_delegation.needs_composition = no_composition
    routed_execution.execute_routed_query = execute_source
    query_success_log.db_runtime.write_execution_receipt = skip_receipt
    for surface in (headless, plugin):
        surface.get_tenant_db = database
        surface.resolve_execution_persona = no_persona
        surface._prepare_governed_stages = prepare
        surface.route_query = route
        app.include_router(surface.router)


if __name__ == "__main__":
    asyncio.run(produce(*sys.argv[1:]))
