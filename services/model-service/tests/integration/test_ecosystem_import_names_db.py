"""Exercise the ecosystem endpoints against the importer harness's tenant schema."""

import pytest
from sqlalchemy import select

from shared.db.models import Model, ProjectConnection
from tests.conftest import async_gen_from
from tests.test_ecosystem_import_endpoints import (
    _VALID_CUBE,
    _VALID_DBT,
    _client,
    _upload,
    _zip_upload,
    admin_client,  # noqa: F401 - endpoint authorization fixture
)
from .test_importer_rehydration_harness import _db_url, _isolated_schema_session, _seed_project

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("admin_client")]


def _orders(route, label="Orders"):
    if route == "atscale":
        return _zip_upload({
            "datasets/orders.yml": (
                "object_type: dataset\nunique_name: orders\ntable: orders\n"
                "columns: [{name: amount, data_type: long}]"
            ),
            "metrics/revenue.yml": (
                "object_type: metric\nunique_name: revenue\ncalculation_method: sum\n"
                "dataset: orders\ncolumn: amount"
            ),
            "models/sales.yml": (
                f"object_type: model\nunique_name: sales\nlabel: {label}\n"
                "metrics: [{unique_name: revenue}]"
            ),
        })
    document, field = (_VALID_DBT, "label") if route == "dbt" else (_VALID_CUBE, "title")
    return _upload(document.replace("name: orders", f"name: orders\n    {field}: {label}"))


@pytest.mark.parametrize("route", ["dbt", "cube", "atscale"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "execute"])
async def test_import_display_name_limits_and_collision(
    tenant_schema_pool, monkeypatch, route, dry_run,
):
    url = _db_url()
    if not url:
        pytest.skip("Requires a PostgreSQL importer database")
    async with _isolated_schema_session(url, tenant_schema_pool) as db:
        project_id, connection_id = await _seed_project(db)
        original = "a" * 64
        db.add(Model(project_id=project_id, slug=original, display_name="Original", seed="fixture"))
        await db.commit()
        monkeypatch.setattr(f"src.api.{route}_import.get_tenant_db", async_gen_from(db))
        path = f"/api/v1/projects/{project_id}/import/{route}"
        valid = "A" * 255
        invalid = valid + "A"
        expected = {original: "Original"}

        async def check_state(placeholder_count=0):
            assert dict((await db.execute(select(Model.slug, Model.display_name))).all()) == expected
            connections = (await db.scalars(select(ProjectConnection.id))).all()
            assert connection_id in connections and len(connections) == 1 + placeholder_count

        async with await _client() as client:
            for field, params, files in (
                ("model_name", {"model_name": invalid}, _orders(route)),
                ("model.display_name", {}, _orders(route, invalid)),
            ):
                response = await client.post(path, params={"dry_run": dry_run, **params}, files=files)
                assert response.status_code == 422, response.text
                detail = response.json()["detail"]
                assert field in detail and "255" in detail
                await check_state()

            response = await client.post(
                path, params={"dry_run": dry_run, "model_name": f" {valid} "}, files=_orders(route),
            )
            assert response.status_code == 200, response.text
            allocated = "a" * 62 + "_2"
            assert response.json()["model_names"] == [allocated]
            if not dry_run:
                expected[allocated] = valid
                # A flush alone must not count as a successful import.
                await db.rollback()
            await check_state(placeholder_count=0 if dry_run else 1)
