"""A5-03: special read tools carry governed execution lineage to the AI gate."""
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.schemas.domains.governance_advanced import KPIEvaluateResponse
from shared.middleware.internal_bypass import internal_request_headers
from src.api import kpis, named_sets


@pytest.mark.asyncio
@pytest.mark.parametrize("internal_first", [False, True])
async def test_kpi_lineage_survives_public_and_internal_cache_reads(internal_first):
    model_id, column_id = uuid.uuid4(), uuid.uuid4()
    lineage = [{"model_id": str(model_id), "column_id": str(column_id)}]
    response = MagicMock(status_code=200)
    response.json.return_value = {"rows": [{"value": 42}], "bound_source_columns": lineage}
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)

    cached = None

    async def evaluate(*_args, **_kwargs):
        nonlocal cached
        if cached is None:
            await kpis._execute_via_router(model_id, "SELECT SUM(value) FROM model", "token")
            cached = KPIEvaluateResponse(value=42)
        return cached

    with (
        patch("httpx.AsyncClient", return_value=context),
        patch.object(kpis, "_evaluate_kpi_internal", evaluate),
    ):
        project_id, kpi_id = uuid.uuid4(), uuid.uuid4()
        for internal in (internal_first, not internal_first, True):
            result = await kpis.evaluate_kpi(
                project_id, model_id, kpi_id,
                types.SimpleNamespace(headers=internal_request_headers() if internal else {}),
                persona_id=None, deployed_only=True,
                current_user=types.SimpleNamespace(tenant_id="tenant"),
            )
            assert result.value == 42
            assert result.bound_source_columns == (lineage if internal else None)


@pytest.mark.asyncio
async def test_dynamic_named_set_preview_carries_router_lineage():
    model_id, column_id = uuid.uuid4(), uuid.uuid4()
    lineage = [{"model_id": str(model_id), "column_id": str(column_id)}]
    with (
        patch.object(named_sets, "_resolve_dim_name", AsyncMock(return_value="region")),
        patch.object(named_sets, "_resolve_measures", AsyncMock(return_value={'sales': '"sales"'})),
        patch.object(named_sets, "_execute_via_router", AsyncMock(return_value={
            "rows": [{"region": "North", "_rank_val": 42}],
            "bound_source_columns": lineage,
        })),
    ):
        items, _explanation, warnings, count, truncated, source_columns = await named_sets._preview_from_builder(
            {"type": "topN", "entity": "region", "measure": "sales", "count": 1},
            None, model_id, "model", "token", MagicMock(), sql_membership=False,
        )
    assert items[0]["caption"] == "North"
    assert warnings == [] and count == 1 and not truncated
    assert source_columns == lineage
