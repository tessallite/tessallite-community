"""KPI threshold authoring through HTTP and PostgreSQL."""

from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import select

from shared.db.models import KPI, KPIVersion, Model, UserAccessBinding
from src.api._scope import ensure_model_in_project

from .test_body_fk_route_adoption_p3c_db import _TABLES
from .test_kpi_exact_precision_db import builder_model  # noqa: F401 - pytest fixture
from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]


@pytest.mark.parametrize(
    "initial,updated",
    [
        (("higher_is_better", "absolute_value"), ("closer_is_better", "percentage_of_target")),
        (("closer_is_better", "percentage_of_target"), ("higher_is_better", "absolute_value")),
    ],
)
async def test_save_and_reload_implicit_kpi_bands(client, override_auth, tenant_schema_pool, initial, updated):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            db.add(UserAccessBinding(
                user_identity=override_auth.user_id, role="modeler", project_id=project_id,
            ))
            await db.commit()
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        def settings(pair, bands):
            direction, evaluation_type = pair
            return {
                "direction": direction,
                "presentation_meta": {"evaluation_type": evaluation_type, "bands": bands},
            }

        with (
            patch("src.api.kpis.get_tenant_db", new=tenant_db),
            patch("src.auth.rbac.get_tenant_db", new=tenant_db),
            patch("src.api.kpis.ensure_model_in_project", new=ensure_model_in_project),
        ):
            created = await client.post(prefix, json={"name": "Revenue", **settings(initial, [])})
            assert created.status_code == 201, created.text
            path = f"{prefix}/{created.json()['id']}"

            async def assert_saved(expected):
                reloaded = await client.get(path)
                assert reloaded.status_code == 200, reloaded.text
                definition = reloaded.json()
                assert {key: definition[key] for key in expected} == expected

            await assert_saved(settings(initial, []))
            # Custom limits survive a round trip, including an intentionally
            # large ratio whose scale cannot be inferred from its magnitude.
            limit = 85 if initial[1] == "absolute_value" else 1.25
            custom = settings(initial, [
                {"label": "Below", "color": "#D32F2F", "min": None, "max": limit, "status": -1},
                {"label": "Good", "color": "#388E3C", "min": limit, "max": None, "status": 1},
            ])
            changed = await client.patch(path, json=custom)
            assert changed.status_code == 200, changed.text
            await assert_saved(custom)

            invalid = await client.patch(path, json=settings(initial, custom["presentation_meta"]["bands"][:1]))
            assert invalid.status_code == 400, invalid.text

            changed = await client.patch(path, json=settings(updated, []))
            assert changed.status_code == 200, changed.text
            await assert_saved(settings(updated, []))


async def test_a_custom_band_reports_only_what_its_author_gave_it(builder_model):
    """Bug-13727: a status is stored, read and scored exactly as authored."""
    client, prefix, _, _, factory = builder_model
    bands = [
        {"label": "Low", "color": "#D32F2F", "min": None, "max": 90},
        {"label": "In range", "color": "#388E3C", "min": 90, "max": 110},
        {"label": "High", "color": "#F57C00", "min": 110, "max": None},
    ]
    meta = {"evaluation_type": "absolute_value", "bands": bands}
    created = await client.post(prefix, json={
        "name": "Operating range", "expression": 'measure("target")', "presentation_meta": meta,
    })
    assert created.status_code == 201, created.text
    kpi_id = UUID(created.json()["id"])
    path = f"{prefix}/{kpi_id}"

    async def check(meta, status, color):
        loaded = await client.get(path)
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["presentation_meta"] == meta
        async with factory() as db:
            assert (await db.get(KPI, kpi_id)).presentation_meta == meta
            version = await db.scalar(select(KPIVersion).where(
                KPIVersion.kpi_id == kpi_id,
            ).order_by(KPIVersion.version_number.desc()).limit(1))
            assert version.snapshot["presentation_meta"] == meta
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        result = evaluated.json()
        assert (result["value"], result["status"], result["status_label"], result["status_color"]) == (
            100, status, "In range", color,
        )

    await check(meta, None, "#388E3C")

    # A status, a colour and a range each change only by the author's hand.
    previous = meta
    for band, status in (
        ({**bands[1], "status": -1}, -1),
        ({**bands[1], "status": 1, "color": "#D32F2F"}, 1),
        ({**bands[1], "color": "#F57C00"}, None),
    ):
        changed = {**meta, "bands": [bands[0], band, bands[2]]}
        updated = await client.patch(
            path, params={"capture_history": True}, json={"presentation_meta": changed},
        )
        assert updated.status_code == 200, updated.text
        history = updated.json()["canvas_history"]
        assert history["before"]["presentation_meta"] == previous
        assert history["after"]["presentation_meta"] == changed
        await check(changed, status, band["color"])
        previous = changed
