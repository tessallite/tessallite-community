"""Known-answer comparison and statistical history on real PostgreSQL."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete

from shared.auth.middleware import CurrentUser
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import Dimension, KPI, KPISnapshot, Model, ModelVersion
from shared.model_snapshot.serialiser import snapshot_model
from src.api import _field_surface, kpis
from src.kpi_cache import KpiEvalCache
from src.kpi_evaluator import EvaluationContext

from .test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


@pytest.fixture
def kpi_bind_transport(monkeypatch):
    async def allow_compiled_statements(*, statements, **_kwargs):
        return [True] * len(statements)

    monkeypatch.setattr(kpis, "probe_binds_batch", allow_compiled_statements)


@pytest.mark.asyncio
async def test_trend_and_z_score_use_history_independent_of_the_sparkline(
    monkeypatch, tenant_schema_pool,
):
    now = datetime(2026, 5, 31, 12, tzinfo=timezone.utc)

    class EvaluationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    async def allow_history(*args, **kwargs):
        return True

    monkeypatch.setattr(kpis, "datetime", EvaluationClock)
    monkeypatch.setattr(kpis, "_kpi_history_available", allow_history)

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            kpi = KPI(id=uuid4(), model_id=model_id, name="Revenue", trend_sparkline_periods=4)
            db.add(kpi)
            await db.flush()
            baselines = [
                (datetime(2026, 4, 30, 12, tzinfo=timezone.utc), 100),
                (datetime(2026, 5, 2, 12, tzinfo=timezone.utc), 500),
                (datetime(2026, 2, 28, 12, tzinfo=timezone.utc), 80),
                (datetime(2025, 5, 31, 12, tzinfo=timezone.utc), 60),
            ]
            recent = [(now - timedelta(days=day), 60 if day % 3 else 90) for day in range(1, 13)]
            db.add_all([
                KPISnapshot(kpi_id=kpi.id, snapshot_at=at, value=value)
                for at, value in [*baselines, *recent]
            ])
            await db.flush()
            ctx = EvaluationContext(
                kpi_id=kpi.id, kpi_name=kpi.name,
                presentation_meta={"evaluation_type": "z_score"},
                format_token="custom", format_custom="${:,.0f}",
            )
            for grain, expected in [("month", Decimal("0.2")), ("quarter", Decimal("0.5")), ("year", Decimal("1"))]:
                ctx.trend_period = grain
                for sparkline_length in (4, 12):
                    kpi.trend_sparkline_periods = sparkline_length
                    result = await kpis._finalize_kpi_response(kpi, ctx, db, 120, None, model_id=model_id)
                    assert len(result.trend_series) == sparkline_length
                    assert result.trend_pct == expected
                    assert result.formatted_value == "$120"
                    # The twelve recent values have mean 70 and population
                    # standard deviation sqrt(200), regardless of display length.
                    assert result.status_position == pytest.approx(50 / (200 ** 0.5))

            from src.kpi_composite import ChildScore, evaluate_composite

            for sparkline_length in (2, 12):
                kpi.trend_sparkline_periods = sparkline_length
                child = ChildScore(kpi_id=str(kpi.id), kpi_name=kpi.name, raw_value=85, target=None, weight=1)
                await kpis._apply_snapshot_bounds_for_min_max(
                    db, [child], [kpi], "min_max", None, None, effective_persona_id=None,
                )
                assert (child.bound_min, child.bound_max) == (60, 90)
                assert evaluate_composite([child], "min_max").composite_score == pytest.approx(Decimal(100 * 25) / 30)

            await db.execute(delete(KPISnapshot).where(KPISnapshot.snapshot_at < now - timedelta(days=12)))
            result = await kpis._finalize_kpi_response(kpi, ctx, db, 120, None, model_id=model_id)
            assert result.trend_label == "Insufficient Data"
            assert result.trend_pct is None

            ctx.trend_period = None
            result = await kpis._finalize_kpi_response(kpi, ctx, db, 120, None, model_id=model_id)
            assert result.trend_pct == Decimal("1")


@pytest.mark.asyncio
async def test_saved_kpi_engines_use_the_same_governed_history_in_single_and_batch(
    monkeypatch, tenant_schema_pool, kpi_bind_transport,
):
    starts_at = datetime(2026, 5, 31, 12, tzinfo=timezone.utc)
    now = starts_at

    class EvaluationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(kpis, "datetime", EvaluationClock)
    baselines = [
        ("month", datetime(2026, 4, 30, 12, tzinfo=timezone.utc), 100, 0.2),
        ("quarter", datetime(2026, 2, 28, 12, tzinfo=timezone.utc), 80, 0.5),
        ("year", datetime(2025, 5, 31, 12, tzinfo=timezone.utc), 60, 1.0),
    ]
    cases = [("python", *baseline) for baseline in baselines] + [("sql", *baselines[0])]
    recent = [(now - timedelta(days=day), {1: 100, 2: 40}.get(day, 70)) for day in range(1, 13)]
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            await acquire_model_definition_lock(db, model_id)
            region = Dimension(id=uuid4(), model_id=model_id, name="region")
            db.add(region)
            db.add(KPI(model_id=model_id, name="Base", expression="literal(120)", is_deployed=True))
            derived = [
                KPI(model_id=model_id, name=f"Compare {grain} in {engine}",
                    expression='kpi("Base")' if engine == "python" else "literal(120)",
                    trend_period=grain, trend_sparkline_periods=2, is_deployed=True,
                    presentation_meta={"evaluation_type": "z_score"})
                for engine, grain, *_ in cases
            ]
            db.add_all(derived)
            await db.flush()
            for kpi, (_, _, prior_at, prior, _) in zip(derived, cases, strict=True):
                db.add_all([
                    KPISnapshot(kpi_id=kpi.id, snapshot_at=at, value=value)
                    for at, value in [(prior_at, prior), *recent]
                ])
            version = ModelVersion(model_id=model_id, version_number=1,
                                   snapshot_json=await snapshot_model(model_id, db), created_by="test")
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            await db.commit()
            ids = [str(kpi.id) for kpi in derived]

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        async def execute_source(*_args, **_kwargs):
            return {"rows": [{"value": 120}]}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        app = FastAPI()
        app.include_router(kpis.router)
        app.dependency_overrides[kpis.get_current_user] = lambda: CurrentUser(
            user_id="history@example.com", tenant_id="history", email="history@example.com", role="tenant_admin",
        )
        prefix = f"/projects/{project_id}/models/{model_id}/kpis"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            def expect_trends(results):
                for result, (engine, _, _, _, expected) in zip(results, cases, strict=True):
                    assert result["value"] == 120
                    assert result["evaluation_path"] == engine
                    assert result["trend_pct"] == expected
                    assert [point["value"] for point in result["trend_series"]] == [40, 100]
                    assert result["status_position"] == pytest.approx(50 / (150 ** 0.5))
                for field in ("status", "status_label", "status_color", "status_score"):
                    assert results[0][field] == results[-1][field]

            single = []
            for kpi_id in ids:
                response = await client.post(f"{prefix}/{kpi_id}/evaluate")
                assert response.status_code == 200, response.text
                single.append(response.json())
            expect_trends(single)
            for kpi_id, saved in zip(ids, single, strict=True):
                preview = await client.post(f"{prefix}/evaluate-adhoc", json={
                    "edit": {"kpi_id": kpi_id, "changes": {}},
                })
                assert preview.status_code == 200, preview.text
                for key in ("value", "evaluation_path", "status", "status_score", "status_label"):
                    assert preview.json()[key] == saved[key]

            filtered = await client.post(f"{prefix}/evaluate-adhoc", json={
                "edit": {"kpi_id": ids[-1], "changes": {}},
                "filters": [{"dimension_id": str(region.id), "operator": "eq", "value": "EU"}],
            })
            assert filtered.status_code == 200, filtered.text
            assert filtered.json()["value"] == 120
            assert filtered.json()["status_position"] is None

            unsaved = await client.post(f"{prefix}/evaluate-adhoc", json={
                "expression": "literal(120)", "presentation_meta": {"evaluation_type": "z_score"},
            })
            assert unsaved.status_code == 200, unsaved.text
            assert unsaved.json()["status_position"] is None

            kpis.get_kpi_cache().invalidate_model(model_id)

            async def batch(**kwargs):
                result = await client.post(f"{prefix}/evaluate-batch", json={"kpi_ids": ids, **kwargs})
                assert result.status_code == 200, result.text
                return result.json()["results"]

            first = await batch()
            expect_trends(first)
            assert all(datetime.fromisoformat(result["evaluated_at"]) == starts_at for result in first)
            now += timedelta(seconds=1)
            assert [result["evaluated_at"] for result in await batch()] == [
                result["evaluated_at"] for result in first
            ]

            for result in await batch(session_vars={"app.region": "EU"}):
                assert result["value"] == 120
                assert result["trend_label"] == "Insufficient Data"
                assert result["trend_series"] is None
                assert result["status"] is None
                assert result["status_position"] is None


@pytest.mark.asyncio
async def test_publish_requires_a_kpi_in_the_deployed_model(monkeypatch, tenant_schema_pool, kpi_bind_transport):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        actor = CurrentUser(
            tenant_id="tenant", user_id="modeler@example.invalid",
            email="modeler@example.invalid", role="tenant_admin",
        )
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            parent = KPI(id=uuid4(), model_id=model_id, name="Profitability", expression="literal(0)",
                         kpi_type="composite", is_deployed=True,
                         deployed_at=datetime(2026, 5, 1, tzinfo=timezone.utc))
            included = KPI(id=uuid4(), model_id=model_id, name="Revenue", expression="literal(10)",
                           parent_kpi_id=parent.id)
            draft = KPI(id=uuid4(), model_id=model_id, name="Draft", expression="20")
            db.add_all([parent, included])
            await db.flush()
            version = ModelVersion(
                id=uuid4(), model_id=model_id, version_number=1, created_by=actor.email,
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add_all([draft, version])
            await db.flush()
            model.deployed_version_id = version.id
            await db.commit()

        with pytest.raises(HTTPException, match="Save and deploy") as exc:
            await kpis.deploy_kpi(model_id, draft.id, actor)
        assert exc.value.status_code == 409
        published = await kpis.deploy_kpi(model_id, included.id, actor)
        assert published.is_deployed is True
        assert published.deployed_at is not None
        async with factory() as db:
            assert (await db.get(KPI, draft.id)).is_deployed is False

        async def execute_source(*_args, **_kwargs):
            return {"rows": [{"value": None}]}

        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        app = FastAPI()
        app.include_router(kpis.router)
        app.dependency_overrides[kpis.get_current_user] = lambda: actor
        prefix = f"/projects/{project_id}/models/{model_id}/kpis"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def inventory():
                response = await client.get(prefix, params={"deployed_only": "true"})
                assert response.status_code == 200, response.text
                return {row["name"]: row for row in response.json()}

            async def batch():
                response = await client.post(f"{prefix}/evaluate-batch", json={
                    "kpi_ids": [str(parent.id), str(included.id)],
                })
                assert response.status_code == 200, response.text
                return response.json()["results"]

            mismatched = await client.get(prefix, params={
                "deployed_only": "true", "expected_deploy_epoch": 100,
            })
            assert mismatched.status_code == 409
            before = await inventory()
            assert datetime.fromisoformat(before["Profitability"]["evaluation_valid_after"]) == published.deployed_at
            _, child_result = await batch()
            assert child_result["withheld"] is False and child_result["value"] is None
            await kpis.undeploy_kpi(model_id, included.id, actor)
            assert await inventory() == {}
            withholds = await batch()
            assert [r["kpi_id"] for r in withholds] == [str(parent.id), str(included.id)]
            assert all(r["withheld"] and r["value"] is None for r in withholds)
            republished = await kpis.deploy_kpi(model_id, included.id, actor)
            after = await inventory()
            assert datetime.fromisoformat(after["Profitability"]["evaluation_valid_after"]) == republished.deployed_at
            assert republished.deployed_at > published.deployed_at


@pytest.mark.asyncio
async def test_standalone_publication_and_deployment_identity_across_requests(
    monkeypatch, tenant_schema_pool, kpi_bind_transport,
):
    """Bug-15959 and Bug-15909: A warm replica and an overlapping deployment."""
    actor = CurrentUser(tenant_id="tenant", user_id="admin@example.invalid",
                        email="admin@example.invalid", role="tenant_admin")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            kpi = KPI(id=uuid4(), model_id=model_id, name="Revenue", expression="literal(10)")
            db.add(kpi)
            await db.flush()
            version = ModelVersion(
                id=uuid4(), model_id=model_id, version_number=1, created_by=actor.email,
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id, model.deploy_epoch = version.id, 1
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        fact_group_id = str(uuid4())
        deploy_after_surface = False

        async def field_surface(*_args, **kwargs):
            if deploy_after_surface:
                async with factory() as db:
                    await acquire_model_definition_lock(db, model_id)
                    row = await db.get(Model, model_id)
                    newer = ModelVersion(
                        model_id=model_id, version_number=2, created_by=actor.email,
                        snapshot_json=version.snapshot_json,
                    )
                    db.add(newer)
                    await db.flush()
                    row.deployed_version_id = newer.id
                    row.deploy_epoch += 1
                    await db.commit()
            return {
                "model_id": str(model_id), "deployed_version_id": str(version.id),
                "fact_group_id": fact_group_id, "persona_id": kwargs["persona_id"],
                **{family: [] for family in (
                    "measures", "dimensions", "hierarchies", "columns", "user_defined_attributes", "targets",
                )},
            }

        source_value, redeploy_during_query = 10, False

        async def execute_source(*_args, **_kwargs):
            nonlocal redeploy_during_query
            if redeploy_during_query and kpis._kpi_dry_run_sql.get() is None:
                redeploy_during_query = False
                async with factory() as db:
                    await acquire_model_definition_lock(db, model_id)
                    row = await db.get(Model, model_id)
                    row.deploy_epoch += 1
                    await db.commit()
            return {"rows": [{"value": source_value}]}

        publisher_cache, reader_cache = KpiEvalCache(), KpiEvalCache()
        active_cache = publisher_cache
        monkeypatch.setattr(kpis, "get_kpi_cache", lambda: active_cache)
        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        monkeypatch.setattr(_field_surface, "bound_field_surface", field_surface)
        app = FastAPI()
        app.include_router(kpis.router)
        app.dependency_overrides[kpis.get_current_user] = lambda: actor
        prefix = f"/projects/{project_id}/models/{model_id}/kpis"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            single = f"{prefix}/{kpi.id}/evaluate"
            batch = f"{prefix}/evaluate-batch"
            batch_body = {"kpi_ids": [str(kpi.id)]}

            async def value():
                response = await client.post(single)
                assert response.status_code == 200, response.text
                return response.json()["value"]

            await kpis.deploy_kpi(model_id, kpi.id, actor)
            active_cache = reader_cache
            assert await value() == 10
            source_value = 20
            assert await value() == 10
            active_cache = publisher_cache
            await kpis.undeploy_kpi(model_id, kpi.id, actor)
            await kpis.deploy_kpi(model_id, kpi.id, actor)
            active_cache = reader_cache
            assert await value() == 20

            for path, body in ((single, None), (batch, batch_body)):
                stale = await client.post(path, json=body, params={"expected_deploy_epoch": 0})
                assert stale.status_code == 409, stale.text
            pinned = {"expected_deployed_version_id": str(version.id), "expected_deploy_epoch": 1}
            correct = await client.post(batch, params=pinned, json=batch_body)
            assert correct.status_code == 200, correct.text
            assert correct.json()["results"][0]["value"] == 20
            redeploy_during_query = True
            raced = await client.post(batch, params=pinned, json=batch_body)
            assert raced.status_code == 409, raced.text
            pinned["expected_deploy_epoch"] = 2
            redeploy_during_query = True
            raced_single = await client.post(single, params=pinned)
            assert raced_single.status_code == 409, raced_single.text
            deploy_after_surface = True
            between_surface_and_evaluation = await client.post(
                batch, json=batch_body, params={"expected_deployed_version_id": str(version.id)},
            )
            assert between_surface_and_evaluation.status_code == 409, between_surface_and_evaluation.text
