"""The internal demand probe cannot expose unpublished models to callers."""
import uuid

import httpx
import pytest
from fastapi import FastAPI

from shared.auth.middleware import CurrentServiceUser, CurrentUser, get_current_user
from shared.auth.service_principal import (
    KPI_EVALUATOR_ROLE,
    SCOPE_POCKET_REFRESH,
    SCOPE_WORKLOAD_BIND,
    create_service_access_token,
)
from src.api.workload_binding import router


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [
    CurrentUser(user_id="admin", tenant_id="test", email="admin", role="system_admin"),
    CurrentServiceUser(principal="pocket-refresh", tenant_id="test", role="system_admin",
                       scopes=[SCOPE_POCKET_REFRESH]),
])
async def test_unpublished_workload_probe_requires_its_own_service_capability(caller):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: caller
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/internal/workload-bind", json={
            "model_id": str(uuid.uuid4()), "version_id": str(uuid.uuid4()),
            "deploy_epoch": 1, "snapshot": {}, "queries": [],
        })
    assert response.status_code == 403


def test_another_service_cannot_mint_the_workload_probe_capability():
    with pytest.raises(ValueError, match="unsupported service scope"):
        create_service_access_token(principal="named-query-refresh", tenant_id="test",
                                    scopes=[SCOPE_WORKLOAD_BIND])


def test_recorded_workload_preserves_relation_alias_map():
    from shared.workload_binding import RecordedWorkload

    aliases = {"sales": "model_sales", "orders": "model_orders"}
    workload = RecordedWorkload(query="SELECT s.id FROM sales s", relation_aliases=aliases)
    assert workload.relation_aliases == aliases
    assert workload.model_dump(mode="json")["relation_aliases"] == aliases


@pytest.mark.asyncio
async def test_recorded_workload_aliases_reach_the_normal_binder(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared.auth.middleware import CurrentUser
    from shared.security.predicate_compiler import Principal
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, WorkloadCaller
    import src.api.routes as routes
    import src.api.workload_binding as workload_binding

    aliases = {"s": "model_sales", "o": "model_orders"}
    user = CurrentUser(user_id="u1", email="u@example.test", tenant_id="t1", role="viewer",
                       roles=["analyst"], account_id=uuid.uuid4())
    caller = WorkloadCaller.from_user(user)
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    model = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    db.execute = AsyncMock(return_value=SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(
            project_id=model.project_id, model_id=model.id, role=user.role,
            is_active=True, token_version=0,
        ), all=lambda: [],
    ))
    seen = {}

    def parse(request):
        seen["request_aliases"] = request.relation_aliases
        return SimpleNamespace(
            relation_aliases=dict(request.relation_aliases),
            requested_group_for=lambda _model_id: None,
        )

    async def bind(logical, *_args, **_kwargs):
        seen["binder_aliases"] = logical.relation_aliases
        return SimpleNamespace()

    monkeypatch.setattr('src.api.query_parameters._parse', parse)
    monkeypatch.setattr(workload_binding, "workload_binding_snapshot", lambda *_args: nullcontext())
    monkeypatch.setattr(workload_binding, "resolve_execution_persona", AsyncMock(return_value=None))
    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', bind)
    monkeypatch.setattr('src.api.governed_query.select_governed_fact_group', AsyncMock(return_value=None))

    body = WorkloadBindRequest(
        model_id=model.id, version_id=uuid.uuid4(), deploy_epoch=1, snapshot={},
        queries=[RecordedWorkload(
            query="SELECT s.id FROM sales s JOIN orders o ON o.id = s.order_id",
            relation_aliases=aliases, principal=Principal(user_identity="u1"), caller=caller,
        )],
    )
    assert await workload_binding.bind_recorded_workloads(db, body) == [True]
    assert seen == {"request_aliases": aliases, "binder_aliases": aliases}




@pytest.mark.asyncio
async def test_recorded_replay_is_admitted_only_by_binding_over_the_personas_model(monkeypatch):
    """Constitution 1.3a: a recorded query reading a column the persona's
    column security withholds fails at binding over the persona's scoped model,
    and the replay verdict is that refusal. No column check runs after binding."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from shared.auth.middleware import CurrentUser
    from shared.security.predicate_compiler import Principal
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, WorkloadCaller
    import src.api.routes as routes
    import src.api.workload_binding as workload_binding
    import src.routing.router as router

    user = CurrentUser(
        user_id="cls-user", email="cls@example.test", tenant_id="t1",
        role="viewer", roles=["analyst"], account_id=uuid.uuid4(),
    )
    caller = WorkloadCaller.from_user(user)
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    persona = SimpleNamespace(id=uuid.uuid4())
    model = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    db.execute = AsyncMock(return_value=SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(
            project_id=model.project_id, model_id=model.id, role=user.role,
            is_active=True, token_version=0,
        ), all=lambda: [],
    ))

    def parse(_request):
        return SimpleNamespace(
            relation_aliases={}, requested_group_for=lambda _model_id: None,
        )

    bind = AsyncMock(side_effect=HTTPException(status_code=403, detail="not in model"))
    post_bind_check = AsyncMock(return_value=[])
    monkeypatch.setattr('src.api.query_parameters._parse', parse)
    monkeypatch.setattr(
        workload_binding, "workload_binding_snapshot", lambda *_args: nullcontext(),
    )
    monkeypatch.setattr(
        workload_binding, "resolve_execution_persona", AsyncMock(return_value=persona),
    )
    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', bind)
    monkeypatch.setattr(router, "_persona_restricted_column_ids", post_bind_check)

    body = WorkloadBindRequest(
        model_id=model.id, version_id=uuid.uuid4(), deploy_epoch=1, snapshot={},
        queries=[RecordedWorkload(
            query="SELECT SUM(revenue) FROM sales", persona_id=persona.id,
            principal=Principal(user_identity="cls-user", roles=frozenset({"analyst"})),
            caller=caller,
        )],
    )
    assert await workload_binding.bind_recorded_workloads(db, body) == [False]
    assert bind.await_args.kwargs["persona"] is persona
    post_bind_check.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mapping_source,fact_sources,expected",
    [
        ("src-a", {"src-a"}, True),
        ("src-b", {"src-a"}, False),
        ("src-a", set(), False),
    ],
    ids=["same-source", "incompatible-source", "unknown-fact-source"],
)
async def test_recorded_replay_reuses_cross_source_mapping_admission(
    monkeypatch, mapping_source, fact_sources, expected,
):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from shared.auth.middleware import CurrentUser
    from shared.security.predicate_compiler import Principal
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, WorkloadCaller
    import src.api.routes as routes
    import src.api.workload_binding as workload_binding

    user = CurrentUser(
        user_id="replay-user", email="replay@example.test", tenant_id="t1",
        role="viewer", roles=["analyst"], account_id=uuid.uuid4(),
    )
    caller = WorkloadCaller.from_user(user)
    monkeypatch.setattr("shared.auth.middleware.require_active_tenant", AsyncMock())
    persona = SimpleNamespace(id=uuid.uuid4())
    model = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    db.execute = AsyncMock(return_value=SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(
            project_id=model.project_id, model_id=model.id, role=user.role,
            is_active=True, token_version=0,
        ), all=lambda: [],
    ))
    bound = SimpleNamespace(model=model, logical_query=SimpleNamespace())
    compiled = SimpleNamespace(mapping_source_ids=[mapping_source], policy_hash="policy",
                               security_column_owners=())

    def parse(_request):
        return SimpleNamespace(
            relation_aliases={}, requested_group_for=lambda _model_id: None,
        )

    monkeypatch.setattr('src.api.query_parameters._parse', parse)
    monkeypatch.setattr(
        workload_binding, "workload_binding_snapshot", lambda *_args: nullcontext(),
    )
    monkeypatch.setattr(
        workload_binding, "resolve_execution_persona", AsyncMock(return_value=persona),
    )
    monkeypatch.setattr('src.security.persona_gate.enforce_persona_gate', AsyncMock())
    monkeypatch.setattr('src.security.persona_gate.merge_default_filters', lambda *_args: None)
    monkeypatch.setattr(
        'src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound),
    )
    monkeypatch.setattr('src.api.governed_query.select_governed_fact_group', AsyncMock(return_value=compiled))
    monkeypatch.setattr('src.security.has_active_rules', lambda _compiled: True)
    monkeypatch.setattr(
        'src.api.governed_query.touched_source_ids', AsyncMock(return_value=fact_sources),
    )

    body = WorkloadBindRequest(
        model_id=model.id, version_id=uuid.uuid4(), deploy_epoch=1, snapshot={},
        queries=[RecordedWorkload(
            query="SELECT SUM(revenue) FROM sales", persona_id=persona.id,
            principal=Principal(user_identity="replay-user", roles=frozenset({"analyst"})),
            caller=caller,
        )],
    )
    assert await workload_binding.bind_recorded_workloads(db, body) == [expected]
    if not expected:
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            await routes._validate_cross_source_user_mapping_compatibility(
                bound, db, compiled,
            )
        assert error.value.status_code == 422
        assert error.value.detail["error_type"] == "rls_cross_source_mapping"


@pytest.mark.asyncio
async def test_an_internal_batch_stops_at_its_callers_deadline(monkeypatch):
    """A caller that gives up must not leave its batch running in the router."""
    import asyncio
    import time

    from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER
    from src.api import workload_binding as module

    cancelled = asyncio.Event()

    async def tenant_db(_tenant_id):
        yield object()

    async def slow_model_load(*_args, **_kwargs):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(module, "get_tenant_db", tenant_db)
    monkeypatch.setattr(module, "load_authorized_model", slow_model_load)
    app = FastAPI()
    app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: CurrentServiceUser(
        principal="model-service-deploy", tenant_id="test", role=KPI_EVALUATOR_ROLE,
        scopes=[SCOPE_WORKLOAD_BIND],
    )
    body = {
        "model_id": str(uuid.uuid4()), "version_id": str(uuid.uuid4()), "deploy_epoch": 1,
        "snapshot": {}, "queries": [],
    }
    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/internal/workload-bind", json=body, headers={NAMED_SET_DEADLINE_HEADER: str(time.time() + 0.2)},
        )
    assert response.status_code == 503, response.text
    assert cancelled.is_set()
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped_on_deployed_source", [True, False])
async def test_mapping_source_admission_reads_the_deployed_tables(monkeypatch, mapped_on_deployed_source):
    """When the statement traces no table, the model's sources come from its
    deployed tables; draft table rows are never read."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from src.api import governed_query

    deployed_source, draft_only_source = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setattr(governed_query, "touched_source_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr('src.security.has_active_rules', lambda _compiled: True)
    bound = SimpleNamespace(
        model=SimpleNamespace(id=uuid.uuid4()),
        deployed_shape=SimpleNamespace(tables_by_id={"t1": {"source_id": deployed_source}}),
    )
    compiled = SimpleNamespace(
        mapping_source_ids=[deployed_source if mapped_on_deployed_source else draft_only_source],
        security_column_owners=(),
    )
    db = AsyncMock()
    db.execute.side_effect = AssertionError("draft table rows were read")

    if mapped_on_deployed_source:
        await governed_query._validate_cross_source_user_mapping_compatibility(bound, db, compiled)
    else:
        with pytest.raises(HTTPException) as error:
            await governed_query._validate_cross_source_user_mapping_compatibility(bound, db, compiled)
        assert error.value.detail["error_type"] == "rls_cross_source_mapping"
