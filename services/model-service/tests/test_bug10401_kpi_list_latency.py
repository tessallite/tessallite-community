"""A KPI list proves every KPI's evaluation statements in one router request."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.api import kpis as module
from .test_kpi_correctness_bugs import _kpi


@pytest.mark.asyncio
async def test_kpi_list_binds_every_kpi_in_one_router_request_and_withholds_denied(monkeypatch):
    """Bug-10401 / Bug-14728: a cold list keeps per-KPI persona verdicts
    without one router round trip per KPI. A statement shared by several
    KPIs is bound once, and only the KPI whose own statement is refused is
    withheld."""
    model_id, project_id, persona_id = uuid4(), uuid4(), uuid4()
    definitions = [_kpi(name=f"KPI {index}") for index in range(7)]
    model = SimpleNamespace(id=model_id)
    statements = {
        row.id: (f"SELECT {index}", "SELECT shared") for index, row in enumerate(definitions)
    }
    requests = []

    class Result:
        def scalars(self):
            return ScalarResult()

    class ScalarResult:
        def all(self):
            return definitions

    class Db:
        async def execute(self, _query):
            return Result()

        async def get(self, _model, _id):
            return model

    async def tenant_db(_tenant_id):
        yield Db()

    async def allowed_role(*_args, **_kwargs):
        return True

    async def persona(*_args, **_kwargs):
        return SimpleNamespace(id=persona_id)

    async def visibility_rows(*_args, **_kwargs):
        return {row.id: row for row in definitions}, [], None

    async def proof(definition, *, persona_id, **_kwargs):
        assert persona_id == str(persona_id_value)
        return module._KpiBindProof(None, statements[definition.id], None)

    async def probe(*, statements, persona_id, **_kwargs):
        assert persona_id == str(persona_id_value)
        requests.append(list(statements))
        return [statement != "SELECT 3" for statement in statements]

    persona_id_value = persona_id
    monkeypatch.setattr(module, "get_tenant_db", tenant_db)
    monkeypatch.setattr(module, "caller_has_role", allowed_role)
    monkeypatch.setattr(module, "resolve_effective_persona", persona)
    monkeypatch.setattr(module, "_kpi_visibility_rows", visibility_rows)
    monkeypatch.setattr(module, "_kpi_policy_fingerprint", lambda *_: asyncio.sleep(0, result="policy"))
    monkeypatch.setattr(module, "_kpi_bind_proof", proof)
    monkeypatch.setattr(module, "probe_binds_batch", probe)
    result = await module.list_kpis(
        project_id, model_id, persona_id=persona_id, deployed_only=False,
        current_user=SimpleNamespace(tenant_id=uuid4(), raw_token="test"), _=None,
    )
    assert [row.id for row in result] == [
        row.id for row in definitions if row.id != definitions[3].id
    ]
    assert len(requests) == 1
    assert sorted(requests[0]) == sorted({*(f"SELECT {index}" for index in range(7)), "SELECT shared"})
