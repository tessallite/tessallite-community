"""Draft batch session ownership with a real capped PostgreSQL pool."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from ..test_kpi_composite_indicators import (  # noqa: F401 - imported pytest fixtures
    builder_dependency_case, deployed_dependency_case,
)

pytestmark = pytest.mark.integration


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True], ids=["draft-only", "mixed"])
@pytest.mark.parametrize("requests", [1, 3], ids=["single", "concurrent"])
async def test_bug12762_draft_preview_reuses_one_connection(client, override_auth, builder_dependency_case, mixed, requests):
    """Real pool checkout refuses a nested acquisition; each preview must finish."""
    import asyncio
    import os
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.db.models import KPI
    from src.kpi_cache import get_kpi_cache

    override_auth.role = "tenant_admin"
    override_auth.roles = ["tenant_admin"]
    c = builder_dependency_case
    draft = KPI(id=uuid.uuid4(), model_id=c.model.id, name="Pool draft", expression="literal(25)",
                target_type="static", target_value=100, is_deployed=False, certification_status="draft")
    c.db.add(draft)
    await c.db.commit()
    ids = [str(draft.id)] + ([str(c.root.id)] if mixed else [])
    schema = (await c.db.execute(text("SELECT current_schema()"))).scalar_one()
    await c.db.commit()
    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"],
        pool_size=1, max_overflow=0, pool_timeout=0.5,
        connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def sessions(_tenant):
        async with factory() as session:
            yield session

    get_kpi_cache().clear()
    try:
        with patch("src.api.kpis.get_tenant_db", sessions):
            responses = await asyncio.gather(*[
                client.post(f"{c.prefix}/evaluate-batch", params={"deployed_only": "false"},
                            json={"kpi_ids": ids}) for _ in range(requests)
            ])
        for response in responses:
            assert response.status_code == 200, response.text
            assert [row["value"] for row in response.json()["results"]] == [25] + ([43.75] if mixed else [])
            assert [row["kpi_id"] for row in response.json()["results"]] == ids
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()
