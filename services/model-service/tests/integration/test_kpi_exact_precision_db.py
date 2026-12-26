"""Bug-12486/12488/12489: real REST, version storage and PostgreSQL arithmetic."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import socket
import sys
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select, text

from shared.auth.middleware import CurrentUser
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import AuditEvent, Dimension, KPI, KPISnapshot, KPIVersion, Measure, Model, ModelVersion
from shared.model_snapshot.serialiser import snapshot_model
from shared.model_snapshot.rehydrator import _insert_kpis
from shared.semantic.kpi_expression import text_literal_source
from src.api import kpis
from src.auth.middleware import get_current_user
from src.kpi_compiler import compile_expression
from src.kpi_evaluator import MeasureValueProvider, _resolve_expression_value
from .test_versioning_consistency_db import _isolated_schema, _seed_model

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="requires disposable PostgreSQL")]


@asynccontextmanager
async def _live_http(app):
    """Run an isolated HTTP listener; port zero asks the OS for an unused port."""
    ready = asyncio.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    server = Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await ready.wait()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}") as client:
                yield client
        finally:
            server.should_exit = True
            await task


@pytest.mark.asyncio
async def test_bug12486_live_rest_create_update_version_save_revert(monkeypatch):
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            # A one-row source for the compiled literal query. This adapter
            # replaces only query transport; the compiler, producer and JSON
            # response are the production implementations.
            await db.execute(text(f'CREATE TABLE "{model.slug}" (marker integer)'))
            await db.execute(text(f'INSERT INTO "{model.slug}" VALUES (1)'))
            await db.commit()

        async def tenant_db(*_args):
            async with factory() as db:
                yield db

        async def execute_source(_model_id, sql, _bearer, **_kwargs):
            async with factory() as db:
                rows = (await db.execute(text(sql))).mappings().all()
                return {"rows": [dict(row) for row in rows], "security_rules_applied": []}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        app = FastAPI()
        app.include_router(kpis.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id="precision@example.com", tenant_id="precision", email="precision@example.com", role="tenant_admin")
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"
        exact = "9007199254740993.125"
        async with _live_http(app) as client:
            created = await client.post(prefix, json={"name": "Exact", "expression": "literal(9007199254740993)",
                "target_type": "static", "target_value": exact, "trend_threshold": 0.03})
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["target_value"] == exact
            kpi_id = body["id"]
            async with factory() as db:
                row = await db.get(KPI, UUID(kpi_id))
                assert row.target_value == Decimal(exact)
                assert str(row.trend_threshold) == "0.03"
                versions = (await db.execute(select(KPIVersion).where(KPIVersion.kpi_id == row.id))).scalars().all()
                assert versions[0].snapshot["target_value"] == exact
                snapshot = await snapshot_model(model_id, db)
                assert snapshot["kpis"][0]["target_value"] == exact
                # Exercise the JSONB boundary used by Save before restore.
                snapshot = json.loads(json.dumps(snapshot))
                saved = ModelVersion(model_id=model_id, version_number=1,
                                     snapshot_json=snapshot, created_by="precision@example.com")
                db.add(saved)
                await db.commit()
                await db.refresh(saved)
                snapshot = saved.snapshot_json
                assert snapshot["kpis"][0]["target_value"] == exact
            changed = await client.patch(f"{prefix}/{kpi_id}", json={"target_value": "9007199254740994.125"})
            assert changed.status_code == 200, changed.text
            assert changed.json()["target_value"] == "9007199254740994.125"
            reverted = await client.post(f"{prefix}/{kpi_id}/versions/1/revert")
            assert reverted.status_code == 200, reverted.text
            assert reverted.json()["target_value"] == exact
            async with factory() as db:
                row = await db.get(KPI, UUID(kpi_id))
                row.target_value = Decimal(1)
                await db.commit()
                await _insert_kpis(model_id, snapshot, db)
                await db.commit()
                await db.refresh(row)
                assert row.target_value == Decimal(exact)
            evaluated = await client.post(f"{prefix}/{kpi_id}/evaluate?deployed_only=false")
            assert evaluated.status_code == 200, evaluated.text
            assert evaluated.json()["value"] == "9007199254740993"
            assert evaluated.json()["target"] == exact
            await _verify_live_jdbc(client.base_url, f"{prefix}/{kpi_id}/evaluate?deployed_only=false", exact)


async def _verify_live_jdbc(base_url, path, expected_target):
    """A separate gateway process reads real REST and serves a real PG client.

    The gateway's existing protocol harness supplies authentication/catalogue;
    its upstream adapter reads this test's live model-service, not canned rows.
    This is a numeric transport proof, not deployment/authentication proof.
    """
    script = r'''
import asyncio, sys
from decimal import Decimal
import httpx
import src.jdbc.server as server
from test_bug9433_extended_protocol_result_shape import _GatewayFixture

async def main():
    async def from_rest(**_kwargs):
        async with httpx.AsyncClient() as client:
            response = await client.post(sys.argv[1] + sys.argv[2])
            response.raise_for_status()
            body = response.json()
        return {"columns": [{"name": "value", "type": "numeric"}, {"name": "target", "type": "numeric"}],
                "rows": [{"value": body["value"], "target": body["target"]}], "route_type": "kpi"}
    columns = [{"name": "value", "data_type": "numeric"}, {"name": "target", "data_type": "numeric"}]
    async with _GatewayFixture(None, table_columns=columns) as gateway:
        server.execute_query = from_rest
        rows = await gateway.fetch('SELECT value, target FROM modely')
        assert rows[0]["value"] == Decimal("9007199254740993"), rows
        assert rows[0]["target"] == Decimal(sys.argv[3]), rows
        assert isinstance(rows[0]["value"], Decimal)
        print("live REST -> JDBC numeric: 9007199254740993 / " + sys.argv[3])
asyncio.run(main())
'''
    gateway = Path(__file__).resolve().parents[3] / "gateway"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(gateway), str(gateway / "tests"), str(gateway.parents[1])])}
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(base_url).rstrip("/"), path, expected_target,
        cwd=gateway, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [" + 1", " - 1", " * 2"])
async def test_bug12488_cross_kpi_fallback_matches_exact_postgres(suffix):
    exact = "1234567890123456789012345678.123456789"
    async def get_kpi(_name):
        return Decimal(exact)
    fallback = await _resolve_expression_value(f'kpi("Exact"){suffix}', MeasureValueProvider(get_kpi_value=get_kpi))
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            compiled = compile_expression(f"literal({exact}){suffix}")
            actual = (await db.execute(text(f"SELECT {compiled.select_expr}"))).scalar_one()
            assert actual == fallback


@pytest.mark.asyncio
@pytest.mark.parametrize(("op", "expected_results"), [
    ("=", (0, 1, 0, 0)),
    ("<>", (1, 0, 1, 0)),
    ("<", (1, 0, 0, 0)),
    ("<=", (1, 1, 0, 0)),
    (">", (0, 0, 1, 0)),
    (">=", (0, 1, 1, 0)),
])
async def test_comparison_condition_fallback_matches_postgres(op, expected_results):
    """Check branch selection below, at and above the threshold and with NULL."""
    fallback_expression = f'if_then_else(kpi("M") {op} literal(0.5), literal(1), literal(0))'
    compiled = compile_expression(f'if_then_else(measure("M") {op} literal(0.5), literal(1), literal(0))')
    sql = text(f'SELECT {compiled.select_expr} FROM (VALUES (CAST(:v AS numeric))) AS t("M")')
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            for value, expected in zip(("0.49", "0.5", "0.51", None), expected_results, strict=True):
                async def get_kpi(_name, value=value):
                    return None if value is None else Decimal(value)

                actual = (await db.execute(sql, {"v": value})).scalar_one()
                fallback = await _resolve_expression_value(
                    fallback_expression, MeasureValueProvider(get_kpi_value=get_kpi),
                )
                assert (actual, fallback) == (expected, expected), (op, value)


@pytest.mark.asyncio
async def test_text_comparison_beside_kpi_reference_matches_postgres(monkeypatch):
    """A kpi() reference sends the KPI to the Python evaluator. Its text
    comparison is decided by the database through the governed path,
    exactly as the compiled conditional is, and never reads text as NULL (Bug-18527)."""
    from src.api.kpis import _build_measure_provider

    cases = [("same", op, "same") for op in ("=", "<>", "<", "<=", ">", ">=")] + [
        ("same", "=", "other"), ("same", "<>", "other"), ("a", "<", "B"), ("B", "<=", "a"),
        ("b", ">", "a"), ("it's", ">=", 'say "it"'),
    ]
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            await db.execute(text('CREATE TABLE "text_comparison" (marker integer)'))
            await db.execute(text('INSERT INTO "text_comparison" VALUES (1)'))
            await db.commit()

        async def execute_source(_model_id, sql, _bearer, **_kwargs):
            async with factory() as db:
                return {"rows": [dict(row) for row in (await db.execute(text(sql))).mappings().all()]}

        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        provider = _build_measure_provider(
            UUID(int=1), "text_comparison", "", {}, kpi_value_cache={"Base": Decimal(10)},
        )
        for left, op, right in cases:
            condition = f"{text_literal_source(left)} {op} {text_literal_source(right)}"
            compiled = compile_expression(f"if_then_else({condition}, literal(10), literal(0))")
            async with factory() as db:
                expected = (await db.execute(text(f"SELECT {compiled.select_expr}"))).scalar_one()
            actual = await _resolve_expression_value(
                f'if_then_else({condition}, kpi("Base"), literal(0))', provider,
            )
            assert actual == expected, (left, op, right)
        assert await _resolve_expression_value(
            'if_then_else("same" = "same", kpi("Base"), literal(0))', provider,
        ) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["9007199254740993", "9007199254740993.125", "0.12345678901234567890123456789"])
async def test_bug12489_compiled_literal_matches_postgres(literal):
    compiled = compile_expression(f"literal({literal})")
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            assert (await db.execute(text(f"SELECT {compiled.select_expr}"))).scalar_one() == Decimal(literal)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sql", "python"])
@pytest.mark.parametrize("direction", ["higher_is_better", "lower_is_better", "closer_is_better"])
@pytest.mark.parametrize("token", ["decimal_2dp", "currency", "percent"])
async def test_exact_formatted_variance_matches_postgres(engine, direction, token):
    """Both post-score pipelines preserve PostgreSQL variance digits (Bug-12592, Bug-14558)."""
    from src.kpi_evaluator import EvaluationContext, evaluate_kpi
    from decimal import localcontext
    from types import SimpleNamespace

    value, target = "1234567890123456789012345678.129", "1"
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            compiled = compile_expression(f"literal({value})")
            sql_value = (await db.execute(text(f"SELECT {compiled.select_expr}"))).scalar_one()
            # Independent native NUMERIC oracle for subtraction AND percent scaling.
            variance, percentage, pp = (await db.execute(text(
                "SELECT CAST(:v AS numeric) - CAST(:t AS numeric), "
                "((CAST(:v AS numeric) - CAST(:t AS numeric)) / abs(CAST(:t AS numeric))) * 100, "
                "(CAST(:v AS numeric) - CAST(:t AS numeric)) * 100"),
                {"v": value, "t": target})).one()
            if direction == "lower_is_better":
                variance, percentage, pp = [x.copy_negate() for x in (variance, percentage, pp)]
            neutral = direction == "closer_is_better"
            prefix = "±" if neutral else ("+" if variance >= 0 else "-")
            expected = (f"{prefix}${variance.copy_abs():,.2f}" if token == "currency" else
                        f"{prefix}{pp.copy_abs():,.1f}pp" if token == "percent" else
                        f"{prefix}{variance.copy_abs():,.2f}")
            ctx = EvaluationContext(kpi_id=UUID(int=1), kpi_name="Exact",
                expression=f"literal({value})", target_type="static", target_value=Decimal(target),
                direction=direction, format_token=token)
            # A hostile ambient context catches abs/negation/multiplication too.
            with localcontext() as context:
                context.prec = 6
                if engine == "sql":
                    response = await kpis._finalize_kpi_response(
                        SimpleNamespace(id=ctx.kpi_id, trend_sparkline_periods=12), ctx, db,
                        sql_value, Decimal(target), request_filtered=True)
                else:
                    response = kpis._result_to_response(await evaluate_kpi(ctx, MeasureValueProvider()))
                wire = json.loads(response.model_dump_json())
                assert wire["formatted_variance"] == expected
                assert wire["formatted_percentage_variance"] == f"{prefix}{percentage.copy_abs():,.1f}%"
                assert context.prec == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["sql", "python"])
@pytest.mark.parametrize("token,expected", [
    (None, "+0.00"), ("decimal_0dp", "+0.00"), ("decimal_1dp", "+0.00"),
    ("decimal_2dp", "+0.00"), ("integer", "+0.00"), ("custom", "+0.00"),
    ("currency", "+$0.00"), ("currency_k", "+$0.00"),
    ("percent", "+0.0pp"), ("percent_decimal", "+0.0pp"),
])
async def test_at_target_variance_sql_and_python_have_one_sign(engine, token, expected):
    """Bug-12662: actual evaluator/finalizer paths keep exact-zero signs aligned."""
    from src.kpi_evaluator import EvaluationContext, evaluate_kpi
    from types import SimpleNamespace

    ctx = EvaluationContext(kpi_id=UUID(int=1), kpi_name="At target",
        expression="literal(100)", target_type="static", target_value=Decimal(100),
        direction="lower_is_better", format_token=token)
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            value, target = (await db.execute(text("SELECT 100::numeric, 100::numeric"))).one()
            if engine == "sql":
                response = await kpis._finalize_kpi_response(
                    SimpleNamespace(id=ctx.kpi_id, trend_sparkline_periods=12), ctx, db,
                    value, target, request_filtered=True)
            else:
                response = kpis._result_to_response(await evaluate_kpi(ctx, MeasureValueProvider()))
            assert response.evaluation_path == engine
            assert json.loads(response.model_dump_json())["formatted_variance"] == expected


@pytest.mark.asyncio
async def test_exact_authored_bands_and_boundary_positions_live_rest(monkeypatch):
    """Exact JSON edges and authored verdicts persist (Bug-12593, Bug-12595, Bug-13727)."""
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            await db.execute(text(f'CREATE TABLE "{model.slug}" (marker integer)'))
            await db.execute(text(f'INSERT INTO "{model.slug}" VALUES (1)'))
            await db.commit()

        async def tenant_db(*_args):
            async with factory() as db:
                yield db

        async def execute_source(_model_id, sql, _bearer, **_kwargs):
            async with factory() as db:
                rows = (await db.execute(text(sql))).mappings().all()
                return {"rows": [dict(row) for row in rows], "security_rules_applied": []}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        app = FastAPI()
        app.include_router(kpis.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id="precision@example.com", tenant_id="precision", email="precision@example.com", role="tenant_admin")
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"
        # Same exact boundaries emitted by both editors for this target.
        bands = [
            {"label": "Off Target", "color": "#388E3C", "status": -1, "min": None, "max": "7205759403792794.5"},
            {"label": "Near Target", "color": "#F57C00", "status": 0, "min": "7205759403792794.5", "max": "9007199254740993.125"},
            {"label": "On Track", "color": "#D32F2F", "status": 1, "min": "9007199254740993.125", "max": None},
        ]
        async with _live_http(app) as client:
            created = await client.post(prefix, json={"name": "Boundary", "expression": "literal(1)",
                "target_type": "static", "target_value": "9007199254740993.125",
                "presentation_meta": {"evaluation_type": "absolute_value", "bands": bands}})
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["presentation_meta"]["bands"] == bands
            async with factory() as db:
                saved = await db.get(KPI, UUID(body["id"]))
                assert saved.presentation_meta["bands"] == bands
            path = f'{prefix}/{body["id"]}'
            # Exact offsets smaller than a binary64 ULP; check both edges.
            cases = [("7205759403792794.499", -1), ("7205759403792794.501", 0),
                     ("9007199254740993.124", 0), ("9007199254740993.126", 1)]
            for value, expected_status in cases:
                updated = await client.patch(path, json={"expression": f"literal({value})"})
                assert updated.status_code == 200, updated.text
                response = await client.post(f"{path}/evaluate?deployed_only=false")
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["status"] == expected_status
                _assert_position_matches_status(result)
            # Direction regeneration in Business Builder and basis selection in
            # Wizard use these same exact lower-is-better absolute defaults.
            lower_bands = [
                {"label": "On Track", "color": "#D32F2F", "status": 1, "min": None, "max": "8106479329266893.8125"},
                {"label": "Near Target", "color": "#F57C00", "status": 0, "min": "8106479329266893.8125", "max": "9008099974666467.2243125"},
                {"label": "Off Target", "color": "#388E3C", "status": -1, "min": "9008099974666467.2243125", "max": None},
            ]
            for value, expected_status in [("8106479329266893.8124", 1), ("8106479329266893.8126", 0),
                                           ("9008099974666467.2243124", 0), ("9008099974666467.2243126", -1)]:
                updated = await client.patch(path, json={"expression": f"literal({value})", "direction": "lower_is_better",
                    "presentation_meta": {"evaluation_type": "absolute_value", "bands": lower_bands}})
                assert updated.status_code == 200, updated.text
                response = await client.post(f"{path}/evaluate?deployed_only=false")
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["status"] == expected_status
                _assert_position_matches_status(result)
            # The review's ratio example rounds to 1.0 as a double.
            for value, expected_status in [("1234567890123456789012345678", 0),
                                           ("1234567890123456789012345680", 1)]:
                updated = await client.patch(path, json={"expression": f"literal({value})",
                    "target_value": "1234567890123456789012345679", "direction": "higher_is_better",
                    "presentation_meta": {"evaluation_type": "percentage_of_target"}})
                assert updated.status_code == 200, updated.text
                response = await client.post(f"{path}/evaluate?deployed_only=false")
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["status"] == expected_status
                _assert_position_matches_status(result)


def _assert_position_matches_status(result):
    position = result["status_position"]
    matches = [b for b in result["status_bands"]
        if (b["min"] is None or position >= b["min"]) and (b["max"] is None or position < b["max"])]
    assert len(matches) == 1, result
    assert matches[0]["color"] == result["status_color"], result


_COMPONENTS = Path(__file__).resolve().parents[4] / "frontend/src/components"


@pytest.fixture
async def builder_model(monkeypatch):
    target_case = json.loads((_COMPONENTS / "KpiBusinessBuilder/measureTargetRestCase.json").read_text())
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            await db.execute(text(f'CREATE TABLE "{model.slug}" (revenue numeric, target numeric, region text)'))
            await db.execute(text(f"""INSERT INTO "{model.slug}" VALUES (50, 60, 'EMEA'), (40, 40, 'APAC')"""))
            for measure in target_case["measures"]:
                db.add(Measure(id=UUID(measure["id"]), model_id=model_id,
                    name=measure["name"], expression=measure["expression"], default_agg="sum"))
            region = Dimension(model_id=model_id, name="region")
            db.add(region)
            await db.commit()

        async def tenant_db(*_args):
            async with factory() as db:
                yield db

        async def execute_source(_model_id, sql, _bearer, **_kwargs):
            async with factory() as db:
                rows = (await db.execute(text(sql))).mappings().all()
                return {"rows": [dict(row) for row in rows], "security_rules_applied": []}

        monkeypatch.setattr(kpis, "get_tenant_db", tenant_db)
        monkeypatch.setattr(kpis, "_execute_via_router", execute_source)
        app = FastAPI()
        app.include_router(kpis.router, prefix="/api/v1")
        caller = f"precision-{model_id}@example.com"
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id=caller, tenant_id="precision", email=caller, role="tenant_admin", raw_token="test-token")
        prefix = f"/api/v1/projects/{project_id}/models/{model_id}/kpis"
        async with _live_http(app) as client:
            yield client, prefix, target_case, str(region.id), factory


@pytest.fixture
def builder_with_binding(builder_model, monkeypatch):
    *_, factory = builder_model

    async def probe(*, statements, **_kwargs):
        async with factory() as db:
            for statement in statements:
                await db.execute(text(f"EXPLAIN {statement}"))
        return [True] * len(statements)

    monkeypatch.setattr(kpis, "probe_binds_batch", probe)
    return builder_model


@pytest.fixture
def builder_model_on_fixed_day(builder_model, monkeypatch):
    execute_source = kpis._execute_via_router

    async def execute_on_fixed_day(model_id, sql, bearer, **kwargs):
        sql = sql.replace(
            'CURRENT_DATE AS "__kpi_reference_day"',
            '''DATE '2024-08-01' AS "__kpi_reference_day"''',
        )
        return await execute_source(model_id, sql, bearer, **kwargs)

    monkeypatch.setattr(kpis, "_execute_via_router", execute_on_fixed_day)
    return builder_model


@pytest.mark.asyncio
async def test_percentile_preview_projects_the_same_expression_as_the_saved_kpi(builder_model):
    client, prefix, target_case, region_id, _ = builder_model
    definition = {
        **target_case["saved"]["business_definition"],
        "filters": [{"dimension_id": region_id, "operator": "eq", "value": "APAC"}],
    }
    expression = 'literal(2) * measure("revenue")'
    metadata = {"evaluation_type": "percentile_rank", "peer_dimension": "region"}
    created = await client.post(prefix, json={
        "name": "Regional revenue", "business_definition": definition,
        "expression": expression, "presentation_meta": metadata,
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={
        "edit": {"kpi_id": kpi_id, "changes": {}},
    })
    fresh_preview = await client.post(f"{prefix}/evaluate-adhoc", json={
        "expression": expression, "presentation_meta": metadata,
        "filters": definition["filters"],
    })
    single = await client.post(f"{prefix}/{kpi_id}/evaluate?deployed_only=false")
    assert preview.status_code == fresh_preview.status_code == single.status_code == 200, (
        preview.text, fresh_preview.text, single.text,
    )
    for response in (preview, fresh_preview, single):
        result = response.json()
        assert (result["value"], result["status_position"], result["evaluation_failed"]) == (80, 50, False), result


@pytest.mark.parametrize(("target_measure", "period_leg"), [
    ("revenue", None), ("target", None), ("revenue", "value"), ("target", "target"),
])
async def test_python_kpi_keeps_value_and_target_populations_in_a_batch(
    builder_model, monkeypatch, target_measure, period_leg,
):
    from sqlglot import exp, parse_one
    from src.kpi_cache import get_kpi_cache

    client, prefix, _, _, factory = builder_model
    execute_source = kpis._execute_via_router
    adjusted_definition = {
        "name": "Adjusted revenue", "expression": 'measure("revenue") + kpi("Offset")',
        "target_type": "expression", "target_expression": f'measure("{target_measure}") - kpi("Offset")',
    }
    if period_leg:
        async with factory() as db:
            model = (await db.scalars(select(Model))).one()
            await acquire_model_definition_lock(db, model.id)
            date_dim = Dimension(model_id=model.id, name="event_date", is_time_dim=True)
            db.add(date_dim)
            await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN event_date DATE'))
            await db.execute(text(f"""
                UPDATE "{model.slug}" SET event_date = CURRENT_DATE -
                    CASE WHEN region = 'EMEA' THEN INTERVAL '1 month' ELSE INTERVAL '0 days' END
            """))
            await db.commit()
        adjusted_definition["time_dimension_id"] = str(date_dim.id)
        field = "expression" if period_leg == "value" else "target_expression"
        period_measure = "target" if period_leg == "value" else "revenue"
        adjusted_definition[field] += f' + prior_period(measure("{period_measure}"), "month")'

    async def execute_with_linked_population(model_id, sql, bearer, **kwargs):
        # The two projections together have an inner population match in EMEA.
        # Each fact queried by itself also includes its own APAC rows.
        statement = parse_one(sql, read="postgres")
        if {field.name for field in statement.find_all(exp.Column)} >= {"revenue", "target"}:
            sql = statement.where("region = 'EMEA'").sql(dialect="postgres")
        return await execute_source(model_id, sql, bearer, **kwargs)

    monkeypatch.setattr(kpis, "_execute_via_router", execute_with_linked_population)
    ids = []
    for definition in (
        {"name": "Offset", "expression": "literal(1)"},
        adjusted_definition,
        {"name": "Budget", "expression": 'measure("target")'},
    ):
        response = await client.post(prefix, json=definition)
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])

    adjusted, unrelated = ids[1:]
    expected = (
        91 + (60 if period_leg == "value" else 0),
        (89 if target_measure == "revenue" else 99) + (50 if period_leg == "target" else 0),
        False,
    )
    single = await client.post(f"{prefix}/{adjusted}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    result = single.json()
    assert (result["value"], result["target"], result["evaluation_failed"]) == expected

    preview_body = {
        "expression": adjusted_definition["expression"],
        "target_expression": adjusted_definition["target_expression"],
        "time_dimension": adjusted_definition.get("time_dimension_id"),
    }
    preview = await client.post(f"{prefix}/evaluate-adhoc", json=preview_body)
    assert preview.status_code == 200, preview.text
    result = preview.json()
    assert (result["value"], result["target"], result["evaluation_failed"]) == expected

    for selected in ([adjusted], [adjusted, unrelated], [unrelated, adjusted]):
        get_kpi_cache().clear()
        batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": selected})
        assert batch.status_code == 200, batch.text
        results = {row["kpi_id"]: row for row in batch.json()["results"]}
        result = results[adjusted]
        assert (result["value"], result["target"], result["evaluation_failed"]) == expected
        if unrelated in results:
            assert results[unrelated]["value"] == 100


@pytest.mark.asyncio
async def test_targetless_absolute_status_agrees_for_sql_and_python(builder_model):
    client, prefix, _, _, _ = builder_model
    ids = []
    for name, expression in (("Actual", "literal(2)"), ("Derived", 'kpi("Actual")')):
        created = await client.post(prefix, json={
            "name": name, "expression": expression,
            "presentation_meta": {"evaluation_type": "absolute_value"},
        })
        assert created.status_code == 201, created.text
        ids.append(created.json()["id"])
    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": ids})
    assert batch.status_code == 200, batch.text
    for result, path in zip(batch.json()["results"], ("sql", "python"), strict=True):
        assert result["evaluation_path"] == path
        assert (result["value"], result["target"], result["status"], result["status_position"]) == (2, None, 1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sql", "python", "composite"])
async def test_transitive_target_reuses_the_value_observation(builder_model, monkeypatch, kind):
    client, prefix, _, _, _ = builder_model
    root = {"name": "Score", "target_type": "expression", "target_expression": 'kpi("Observation")'}
    if kind == "composite":
        parent = await client.post(prefix, json={"name": root["name"], "kpi_type": "composite"})
        assert parent.status_code == 201, parent.text
    observation = await client.post(prefix, json={
        "name": "Observation", "expression": 'sum(measure("revenue"))',
        "target_type": "static", "target_value": 100,
        **({"parent_kpi_id": parent.json()["id"], "weight": 1} if kind == "composite" else {}),
    })
    assert observation.status_code == 201, observation.text
    if kind == "composite":
        score = await client.patch(f'{prefix}/{parent.json()["id"]}', json={
            "target_type": root["target_type"], "target_expression": root["target_expression"],
        })
        assert score.status_code == 200, score.text
        preview = None
    else:
        middle = await client.post(prefix, json={
            "name": "Middle", "expression": 'kpi("Observation")',
        })
        assert middle.status_code == 201, middle.text
        root["expression"] = 'kpi("Middle")' if kind == "python" else "literal(25)"
        if kind == "sql":
            root["target_expression"] = 'kpi("Middle") + kpi("Observation")'
        score = await client.post(prefix, json=root)
        assert score.status_code == 201, score.text
        preview = {key: root[key] for key in ("expression", "target_expression")}

    read_count = 0
    execute_source = kpis._execute_via_router

    async def execute_with_changing_revenue(model_id, sql, bearer, **kwargs):
        nonlocal read_count
        if 'SUM("revenue") AS value' in sql and "m0" not in sql:
            read_count += 1
            return {"rows": [{"value": 90 + read_count}]}
        return await execute_source(model_id, sql, bearer, **kwargs)

    monkeypatch.setattr(kpis, "_execute_via_router", execute_with_changing_revenue)
    score_id, observation_id = score.json()["id"], observation.json()["id"]
    def expected(observation):
        return (25, 2 * observation) if kind == "sql" else (observation, observation)

    single = await client.post(f"{prefix}/{score_id}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    assert read_count == 1
    assert (single.json()["value"], single.json()["target"]) == expected(91)

    if preview is not None:
        response = await client.post(f"{prefix}/evaluate-adhoc", json=preview)
        assert response.status_code == 200, response.text
        assert read_count == 2
        assert (response.json()["value"], response.json()["target"]) == expected(92)

    before_batch = read_count
    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={
        "kpi_ids": [score_id, observation_id],
    })
    assert batch.status_code == 200, batch.text
    assert read_count == before_batch + 1
    result, observed = batch.json()["results"]
    assert observed["value"] == 90 + read_count
    assert (result["value"], result["target"]) == expected(observed["value"])


@pytest.mark.asyncio
async def test_definition_filters_do_not_narrow_referenced_kpis(builder_model):
    client, prefix, target_case, region_id, _ = builder_model
    template = {key: value for key, value in target_case["saved"]["business_definition"].items()
                if key != "target"}
    apac = {"dimension_id": region_id, "operator": "eq", "value": "APAC"}
    emea = {"dimension_id": region_id, "operator": "eq", "value": "EMEA"}
    child = await client.post(prefix, json={
        "name": "Regional Revenue", "business_definition": {
            **template, "filters": [apac],
        },
    })
    assert child.status_code == 201, child.text
    definition = {
        **template, "filters": [emea],
        "target": {"type": "expression", "expression": 'kpi("Regional Revenue")'},
    }
    expression = 'measure("revenue") + kpi("Regional Revenue")'
    parent = await client.post(prefix, json={
        "name": "Compared Revenue", "business_definition": definition, "expression": expression,
    })
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    single = await client.post(f"{prefix}/{parent_id}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    assert (single.json()["value"], single.json()["target"]) == (90, 40)
    for filters, expected in [([], (90, 40)), ([emea], (None, None))]:
        preview = await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": parent_id, "changes": {}}, "filters": filters,
        })
        batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={
            "kpi_ids": [parent_id], "filters": filters,
        })
        assert preview.status_code == batch.status_code == 200, (preview.text, batch.text)
        for result in (preview.json(), batch.json()["results"][0]):
            assert (result["value"], result["target"]) == expected
            assert result["evaluation_failed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("value_uses_reference", [False, True], ids=["sql-value", "python-value"])
async def test_preview_request_slice_matches_batch_after_a_pending_dimension_rename(
    builder_with_binding, value_uses_reference,
):
    """Serving binds the slice to its published dimension (Bug-16739)."""
    client, prefix, _, region_id, factory = builder_with_binding
    target = await client.post(prefix, json={
        "name": "Regional target", "expression": 'measure("target")',
    })
    assert target.status_code == 201, target.text
    expression = 'measure("revenue")'
    if value_uses_reference:
        expression += ' + kpi("Regional target")'
    definition = {"expression": expression, "target_expression": 'kpi("Regional target")'}
    score = await client.post(prefix, json={
        **definition, "name": "Regional score", "target_type": "expression",
    })
    assert score.status_code == 201, score.text
    score_id = score.json()["id"]

    async with factory() as db:
        region = await db.get(Dimension, UUID(region_id))
        await acquire_model_definition_lock(db, region.model_id)
        model = await db.get(Model, region.model_id)
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN market text'))
        await db.execute(text(f"""UPDATE "{model.slug}"
            SET market = CASE WHEN region = 'EMEA' THEN 'APAC' ELSE 'EMEA' END"""))
        market = Dimension(model_id=model.id, name="market")
        db.add(market)
        for kpi_id in (score_id, target.json()["id"]):
            saved = await db.get(KPI, UUID(kpi_id))
            saved.is_deployed = True
        await db.flush()
        snapshot = await snapshot_model(model.id, db)
        version = ModelVersion(model_id=model.id, version_number=1, created_by="test", snapshot_json=snapshot)
        db.add(version)
        await db.flush()
        model.deployed_version_id = version.id
        market.name = "territory"
        await db.flush()
        region.name = "market"
        draft_dimension = Dimension(model_id=model.id, name="draft_region")
        db.add(draft_dimension)
        await db.flush()
        draft_dimension_id = str(draft_dimension.id)
        await db.commit()

    filters = [{"dimension_id": region_id, "operator": "eq", "value": "EMEA"}]
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={**definition, "filters": filters})
    batch = await client.post(f"{prefix}/evaluate-batch", json={"kpi_ids": [score_id], "filters": filters})
    assert preview.status_code == batch.status_code == 200, (preview.text, batch.text)
    expected = (110 if value_uses_reference else 50, 60)
    for result in (batch.json()["results"][0], preview.json()):
        assert not result["evaluation_failed"], result
        assert (result["value"], result["target"]) == expected

    if not value_uses_reference:
        filters[0]["dimension_id"] = draft_dimension_id
        refused = await client.post(f"{prefix}/evaluate-adhoc", json={**definition, "filters": filters})
        assert refused.status_code == 400, refused.text
        assert "unknown dimension_id" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_preview_excludes_unfiltered_composite_history_from_a_request_slice(builder_model):
    client, prefix, _, region_id, factory = builder_model
    parent = await client.post(prefix, json={
        "name": "Regional Score", "kpi_type": "composite",
        "presentation_meta": {"normalisation_method": "min_max"},
    })
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    child = await client.post(prefix, json={
        "name": "Revenue Input", "parent_kpi_id": parent_id, "weight": 1,
        "expression": 'measure("revenue")',
    })
    assert child.status_code == 201, child.text
    async with factory() as db:
        now = datetime.now(timezone.utc)
        db.add_all([
            KPISnapshot(kpi_id=UUID(child.json()["id"]), snapshot_at=now - timedelta(days=days), value=value)
            for days, value in ((1, 100), (2, 0))
        ])
        await db.commit()

    for filters, expected in [
        ([], 90),
        ([{"dimension_id": region_id, "operator": "eq", "value": "APAC"}], None),
    ]:
        preview = await client.post(f"{prefix}/evaluate-adhoc", json={
            "expression": 'kpi("Regional Score")', "filters": filters,
        })
        batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={
            "kpi_ids": [parent_id], "filters": filters,
        })
        assert preview.status_code == batch.status_code == 200, (preview.text, batch.text)
        assert preview.json()["value"] == batch.json()["results"][0]["value"] == expected


@pytest.mark.asyncio
async def test_composite_history_recovers_weighted_members_atomically(builder_model):
    client, prefix, _, _, factory = builder_model
    parent = await client.post(prefix, json={"name": "Quality", "kpi_type": "composite"})
    parent_id = parent.json()["id"]
    children = {}
    for name, value, weight in [("First", 20, 1), ("Second", 80, 3)]:
        child = await client.post(prefix, json={
            "name": name, "expression": f"literal({value})", "weight": weight,
            "parent_kpi_id": parent_id, "target_type": "static", "target_value": 100,
        })
        assert child.status_code == 201, child.text
        children[child.json()["id"]] = weight

    async def membership():
        async with factory() as db:
            return {str(row.id): (str(row.parent_kpi_id) if row.parent_kpi_id else None, row.weight)
                    for row in await db.scalars(select(KPI).where(KPI.id.in_([UUID(k) for k in children])))}

    async def score():
        response = await client.post(f"{prefix}/{parent_id}/evaluate?deployed_only=false")
        assert response.status_code == 200, response.text
        assert response.json()["value"] == 65

    refused = await client.delete(f"{prefix}/{parent_id}", params={"capture_history": True, "replay_history": True})
    assert refused.status_code == 409, refused.text
    await score()
    params = {"capture_history": True}
    for _ in range(2):
        deleted = await client.delete(f"{prefix}/{parent_id}", params=params)
        assert deleted.status_code == 200, deleted.text
        assert await membership() == {key: (None, weight) for key, weight in children.items()}
        partial = deleted.json()
        partial["composition_recovery"]["child_ids"].pop()
        refused = await client.post(prefix, json=partial)
        assert refused.status_code == 409, refused.text
        restored = await client.post(prefix, json=deleted.json())
        assert restored.status_code == 201, restored.text
        parent_id = restored.json()["id"]
        assert await membership() == {key: (parent_id, weight) for key, weight in children.items()}
        await score()
        params.update(replay_history=True, expected_child_ids=list(children))

    deleted = await client.delete(f"{prefix}/{parent_id}", params=params)
    other = await client.post(prefix, json={"name": "Other", "kpi_type": "composite"})
    changed = await client.patch(f"{prefix}/{next(iter(children))}", json={"parent_kpi_id": other.json()["id"]})
    assert changed.status_code == 200, changed.text
    before = await membership()
    refused = await client.post(prefix, json=deleted.json())
    assert refused.status_code == 409, refused.text
    assert await membership() == before
    async with factory() as db:
        assert await db.scalar(select(KPI.id).where(KPI.name == "Quality")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("defects, expected", [(0, 75), (1, 25)])
async def test_composite_scores_a_lower_is_better_child_against_a_zero_target(builder_model, defects, expected):
    client, prefix, _, _, _ = builder_model
    parent = await client.post(prefix, json={"name": "Quality Score", "kpi_type": "composite"})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    for name, expression, target, direction in [
        ("Defects", f"literal({defects})", 0, "lower_is_better"),
        ("Revenue Share", "literal(50)", 100, "higher_is_better"),
    ]:
        child = await client.post(prefix, json={
            "name": name, "expression": expression, "parent_kpi_id": parent_id, "weight": 1,
            "target_type": "static", "target_value": target, "direction": direction,
        })
        assert child.status_code == 201, child.text

    single = await client.post(f"{prefix}/{parent_id}/evaluate?deployed_only=false")
    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": [parent_id]})
    assert single.status_code == batch.status_code == 200, (single.text, batch.text)
    assert single.json()["value"] == batch.json()["results"][0]["value"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("top_level", [
    {"target_type": "none"}, {"target_type": None}, {"target_type": "measure"},
    {"target_type": "static", "target_value": "101"},
    {"target_type": "static", "target_value": None},
])
async def test_guided_create_refuses_conflicting_target_fields(builder_model, top_level):
    client, prefix, target_case, _, _ = builder_model
    definition = {
        **target_case["saved"]["business_definition"],
        "target": {"type": "static", "value": "100"},
    }
    authored = {"name": "Revenue Goal", "business_definition": definition}
    rejected = await client.post(prefix, json={**authored, **top_level})
    assert rejected.status_code == 400, rejected.text
    assert "business_definition.target" in rejected.json()["detail"]
    accepted = await client.post(prefix, json={
        **authored, "target_type": "static", "target_value": "100.00",
    })
    assert accepted.status_code == 201, accepted.text
    assert (accepted.json()["target_type"], accepted.json()["target_value"]) == ("static", 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ['measure("revenue")', 'kpi("Observation")'])
@pytest.mark.parametrize("failed", [False, True], ids=["empty", "failed"])
async def test_preview_distinguishes_a_failed_target_from_no_data(builder_model, monkeypatch, expression, failed):
    client, prefix, _, _, _ = builder_model
    observed = await client.post(prefix, json={"name": "Observation", "expression": 'measure("revenue")'})
    assert observed.status_code == 201, observed.text
    execute_source = kpis._execute_via_router

    async def execute_target(model_id, sql, bearer, **kwargs):
        if 'SUM("target") AS value' in sql:
            if failed:
                raise ValueError("Target source unavailable")
            return {"rows": [(None,)]}
        return await execute_source(model_id, sql, bearer, **kwargs)

    monkeypatch.setattr(kpis, "_execute_via_router", execute_target)
    definition = {
        "expression": expression, "target_expression": 'measure("target")',
        "presentation_meta": {"evaluation_type": "absolute_value", "bands": [
            {"label": "Low", "status": -1, "color": "#AA0000", "min": None, "max": 80},
            {"label": "High", "status": 1, "color": "#008000", "min": 80, "max": None},
        ]},
    }
    created = await client.post(prefix, json={
        **definition, "name": "With Goal", "target_type": "expression",
    })
    assert created.status_code == 201, created.text
    preview = await client.post(f"{prefix}/evaluate-adhoc", json=definition)
    saved = await client.post(f'{prefix}/{created.json()["id"]}/evaluate?deployed_only=false')
    assert preview.status_code == saved.status_code == 200, (preview.text, saved.text)
    for result in (preview.json(), saved.json()):
        assert (result["value"], result["target"], result["evaluation_failed"]) == (90, None, failed)
        assert result["evaluation_failure_reason"] == ("Target query failed" if failed else None)
        assert (result["status_label"], result["status_position"]) == ("High", 90)


@pytest.mark.asyncio
async def test_builder_target_and_variance_chart_rest_contract(builder_model):
    """Bug-12659/12660: REST validates the same fixtures the real UI consumes/emits.

    Only governed query transport/auth are isolated; real compilation, PostgreSQL,
    persistence, evaluation, response serialization and UI contracts are checked.
    """
    client, prefix, target_case, _, _ = builder_model
    chart_cases = json.loads((_COMPONENTS / "KpiScorecard/varianceRestCases.json").read_text())
    created = await client.post(prefix, json={"name": "Target roundtrip", "expression": "literal(90)"})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    # The guided-only PATCH compiles a measure expression from the embedded ID.
    patched = await client.patch(path, json={"business_definition": target_case["patched"]["business_definition"]})
    assert patched.status_code == 200, patched.text
    for key in ("target_type", "target_measure_id", "target_expression"):
        assert patched.json()[key] == target_case["patched"][key]
    for payload in (None, target_case["saved"]):
        if payload is not None:
            saved = await client.patch(path, json=payload)
            assert saved.status_code == 200, saved.text
        response = await client.post(f"{path}/evaluate?deployed_only=false")
        assert response.status_code == 200, response.text
        result = response.json()
        assert Decimal(str(result["value"])) == 90
        assert Decimal(str(result["target"])) == 100
        assert result["status"] == 0
    measure_definition = target_case["patched"]["business_definition"]
    measure_target = {
        "business_definition": measure_definition, "target_type": "measure",
        "target_measure_id": measure_definition["target"]["measure_id"],
        "target_expression": None, "target_value": None, "target_period": None,
    }
    expression_target = {
        "business_definition": {**measure_definition, "target": {"type": "expression", "expression": "literal(120)"}},
        "target_type": "expression", "target_expression": "literal(120)",
        "target_measure_id": None, "target_value": None, "target_period": None,
    }
    for payload, target in ((measure_target, 100), (expression_target, 120),
                            (measure_target, 100), (expression_target, 120)):
        saved = await client.patch(path, json=payload)
        assert saved.status_code == 200, saved.text
        response = await client.post(f"{path}/evaluate?deployed_only=false")
        assert response.status_code == 200, response.text
        assert response.json()["target"] == target
    # These exact responses feed the actual ECharts needle render tests.
    for sample in chart_cases:
        updated = await client.patch(path, json={"expression": f'literal({sample["value"]})',
            "business_definition": None, "target_type": "static", "target_value": 100,
            "target_expression": None, "presentation_meta": {"evaluation_type": sample["mode"]}})
        assert updated.status_code == 200, updated.text
        response = await client.post(f"{path}/evaluate?deployed_only=false")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == sample["status"]
        assert result["status_color"] == sample["color"]
        assert result["status_position"] == sample["position"]
        edge = -20 if sample["mode"] == "absolute_variance" else -0.2
        edge_text = str(float(edge))
        assert result["status_bands"] == [
            {"label": "Off Target", "color": "#D32F2F", "status": -1, "min": None, "max": edge,
             "min_text": None, "max_text": edge_text},
            {"label": "Near Target", "color": "#F57C00", "status": 0, "min": edge, "max": 0,
             "min_text": edge_text, "max_text": "0.0"},
            {"label": "On Track", "color": "#388E3C", "status": 1, "min": 0, "max": None,
             "min_text": "0.0", "max_text": None},
        ]


@pytest.mark.asyncio
async def test_revert_restores_the_guided_filter(builder_model):
    """A filter-only edit changes the evaluated slice and can be reverted."""
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["saved"]["business_definition"]
    created = await client.post(prefix, json={"name": "Regional revenue", "expression": "literal(90)"})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    evaluate = f"{path}/evaluate?deployed_only=false"
    for region, expected in (("EMEA", (50, 60)), ("APAC", (40, 40))):
        filtered = {**definition, "filters": [
            {"dimension_id": region_id, "operator": "eq", "values": [region]},
        ]}
        updated = await client.patch(path, json={"business_definition": filtered})
        assert updated.status_code == 200, updated.text
        response = await client.post(evaluate)
        assert response.status_code == 200, response.text
        assert (response.json()["value"], response.json()["target"]) == expected

    reverted = await client.post(f"{path}/versions/2/revert")
    assert reverted.status_code == 200, reverted.text
    response = await client.post(evaluate)
    assert response.status_code == 200, response.text
    assert (response.json()["value"], response.json()["target"]) == (50, 60)

    history = await client.get(f"{path}/versions")
    assert history.status_code == 200, history.text
    snapshots = {item["version_number"]: item["snapshot"] for item in history.json()}
    assert snapshots[2]["business_definition"]["filters"][0]["values"] == ["EMEA"]
    assert snapshots[3]["business_definition"]["filters"][0]["values"] == ["APAC"]

    async with factory() as db:
        legacy_version = await db.scalar(select(KPIVersion).where(
            KPIVersion.kpi_id == UUID(created.json()["id"]), KPIVersion.version_number == 3,
        ))
        legacy_version.snapshot = {key: value for key, value in legacy_version.snapshot.items()
                                   if key != "business_definition"}
        await db.commit()
    reverted = await client.post(f"{path}/versions/1/revert")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["business_definition"] is None

    refused = await client.post(f"{path}/versions/3/revert")
    assert refused.status_code == 409, refused.text
    history = await client.get(f"{path}/versions")
    assert history.status_code == 200, history.text
    assert [item["version_number"] for item in history.json()] == [5, 4, 3, 2, 1]
    response = await client.post(evaluate)
    assert response.status_code == 200, response.text
    assert (response.json()["value"], response.json()["target"]) == (90, None)


@pytest.mark.asyncio
async def test_guided_measure_target_keeps_its_identity_across_filter_edits_and_history(builder_model):
    """Bug-16235: Delete and recreate the authored measure before renaming it."""
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    measure_id = definition["target"]["measure_id"]
    created = await client.post(prefix, json={"name": "Regional revenue", "business_definition": definition})
    assert created.status_code == 201, created.text
    saved = created.json()
    assert saved["target_measure_id"] is None
    deleted = await client.delete(f'{prefix}/{saved["id"]}', params={"capture_history": True})
    assert deleted.status_code == 200, deleted.text
    recreated = await client.post(prefix, json=deleted.json())
    assert recreated.status_code == 201, recreated.text
    saved = recreated.json()
    assert saved["target_measure_id"] is None
    path = f'{prefix}/{saved["id"]}'
    filtered = {**saved["business_definition"], "filters": [
        {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
    ]}
    edited = await client.patch(path, json={"business_definition": filtered})
    assert edited.status_code == 200, edited.text

    async with factory() as db:
        model_id = UUID(saved["model_id"])
        await acquire_model_definition_lock(db, model_id)
        model = await db.get(Model, model_id)
        original = await db.get(Measure, UUID(measure_id))
        reused_name = Measure(
            model_id=original.model_id, name=original.name, expression="SUM(revenue)", default_agg="sum",
        )
        original.name = "renamed_target"
        original.expression = "SUM(renamed_target)"
        # The test router executes against a table exposing the logical measure names.
        await db.execute(text(f'ALTER TABLE "{model.slug}" RENAME COLUMN target TO renamed_target'))
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN target numeric GENERATED ALWAYS AS (revenue) STORED'))
        await db.flush()
        db.add(reused_name)
        await db.commit()

    builder_undo = {
        "business_definition": edited.json()["business_definition"],
        "target_type": "measure", "target_measure_id": measure_id, "target_expression": None,
    }
    builder_redo = {**target_case["saved"], "target_expression": None}
    for payload, expected in ((target_case["saved"], 100), (builder_undo, 60), (builder_redo, 100), (None, 100)):
        if payload is None:
            response = await client.post(f"{path}/versions/1/revert")
        else:
            response = await client.patch(path, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["business_definition"]["target"] == definition["target"]
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["target"] == expected

    async with factory() as db:
        await acquire_model_definition_lock(db, UUID(saved["model_id"]))
        original = await db.get(Measure, UUID(measure_id))
        await db.delete(original)
        await db.commit()

    changed_filters = {**edited.json()["business_definition"], "filters": []}
    rejected_edit = await client.patch(path, json={"business_definition": changed_filters})
    rejected_replays = [await client.patch(path, json=payload) for payload in (builder_undo, builder_redo)]
    rejected_restores = [await client.post(f"{path}/versions/{number}/revert") for number in (1, 5)]
    for response in (rejected_edit, *rejected_replays, *rejected_restores):
        assert response.status_code == 400, response.text
        assert any(measure_id in error for error in response.json()["detail"]["errors"])
    versions = await client.get(f"{path}/versions")
    assert versions.status_code == 200, versions.text
    assert [item["version_number"] for item in versions.json()] == [6, 5, 4, 3, 2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("guided_window", [False, True], ids=["wizard", "business-builder"])
async def test_canvas_replays_the_previous_date_and_legacy_authored_target(builder_model, guided_window):
    """Bug-16178 and Bug-16258: Undo and redo both editor request shapes."""
    client, prefix, target_case, _, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    model_id = UUID(prefix.split("/")[-2])
    async with factory() as db:
        await acquire_model_definition_lock(db, model_id)
        model = await db.get(Model, model_id)
        order_date = Dimension(model_id=model_id, name="order_date", is_time_dim=True)
        delivery_date = Dimension(model_id=model_id, name="delivery_date", is_time_dim=True)
        db.add_all([order_date, delivery_date])
        await db.execute(text(
            f'ALTER TABLE "{model.slug}" ADD COLUMN order_date date DEFAULT CURRENT_DATE, '
            'ADD COLUMN delivery_date date DEFAULT CURRENT_DATE'
        ))
        await db.commit()
    created = await client.post(prefix, json={
        "name": "Revenue comparison", "time_dimension_id": str(order_date.id), "business_definition": definition,
    })
    assert created.status_code == 201, created.text
    kpi_id = UUID(created.json()["id"])
    path = f"{prefix}/{kpi_id}"
    async with factory() as db:
        await acquire_model_definition_lock(db, model_id)
        row = await db.get(KPI, kpi_id)
        row.target_expression = "literal(125)"
        await db.commit()

    replacement = {"target_type": "static", "target_value": 120}
    if guided_window:
        replacement["business_definition"] = {
            **definition, "time_window": {"dimension_id": str(delivery_date.id), "preset": "this_year"},
        }
    else:
        replacement["time_dimension_id"] = str(delivery_date.id)
    edited = await client.patch(path, params={"capture_history": True}, json=replacement)
    assert edited.status_code == 200, edited.text
    history = edited.json()["canvas_history"]
    for action, date_id, target in (("before", order_date.id, 125), ("after", delivery_date.id, 120)):
        replay = await client.patch(path, params={"replay_history": True}, json=history[action])
        assert replay.status_code == 200, replay.text
        assert replay.json()["time_dimension_id"] == str(date_id)
        evaluated = await client.post(f"{path}/evaluate", params={"deployed_only": False})
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["target"] == target


@pytest.mark.asyncio
async def test_canvas_replays_authored_value_when_it_matches_the_current_expression(builder_model):
    client, prefix, target_case, _, _ = builder_model
    definition = target_case["patched"]["business_definition"]
    authored = 'sum(measure("target"))'
    saved = await client.post(prefix, json={
        "name": "Revenue comparison", "expression": authored, "business_definition": definition,
    })
    assert saved.status_code == 201, saved.text
    path = f'{prefix}/{saved.json()["id"]}'

    replacement = {
        **definition, "formula": {
            **definition["formula"], "measure_id": definition["target"]["measure_id"],
        },
    }
    saved = await client.patch(path, params={"capture_history": True}, json={
        "business_definition": replacement,
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["expression"] == authored
    history = saved.json()["canvas_history"]
    for action in ("before", "after"):
        replay = await client.patch(path, params={"replay_history": True}, json=history[action])
        assert replay.status_code == 200, replay.text
        assert replay.json()["expression"] == authored
        result = await client.post(f"{path}/evaluate?deployed_only=false")
        assert result.status_code == 200, result.text
        assert result.json()["value"] == 100

    invalid = await client.patch(path, params={"replay_history": True}, json={
        **history["before"], "expression": 'measure("unknown")',
    })
    assert invalid.status_code == 400, invalid.text


@pytest.mark.asyncio
async def test_canvas_undo_and_edit_preview_clear_unset_presentation(builder_model):
    client, prefix, target_case, _, _ = builder_model
    created = await client.post(prefix, json={
        "name": "Revenue comparison", "business_definition": target_case["patched"]["business_definition"],
    })
    assert created.status_code == 201, created.text
    assert created.json()["presentation_meta"] is None
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    evaluate = f"{path}/evaluate?deployed_only=false"
    baseline = await client.post(evaluate)
    assert baseline.status_code == 200, baseline.text
    default_label = baseline.json()["status_label"]

    custom_bands = {"bands": [
        {"label": "At risk", "color": "#D32F2F", "min": None, "max": 1.1, "status": -1},
        {"label": "Ahead", "color": "#388E3C", "min": 1.1, "max": None, "status": 1},
    ]}
    saved = await client.patch(path, params={"capture_history": True}, json={"presentation_meta": custom_bands})
    assert saved.status_code == 200, saved.text
    history = saved.json()["canvas_history"]

    for changes, label in (({}, "At risk"), ({"presentation_meta": None}, default_label)):
        preview = await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": kpi_id, "changes": changes},
        })
        assert preview.status_code == 200, preview.text
        assert preview.json()["status_label"] == label

    for action, presentation, label in (
        ("before", None, default_label),
        ("after", custom_bands, "At risk"),
    ):
        replay = await client.patch(path, params={"replay_history": True}, json=history[action])
        assert replay.status_code == 200, replay.text
        assert replay.json()["presentation_meta"] == presentation
        result = await client.post(evaluate)
        assert result.status_code == 200, result.text
        assert result.json()["status_label"] == label


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", [False, True], ids=["repair", "delete"])
@pytest.mark.parametrize("invalid_presentation", [
    pytest.param(None, id="missing-provenance"),
    pytest.param({"evaluation_type": "unknown"}, id="unsupported-evaluation"),
    pytest.param({"evaluation_type": []}, id="malformed-evaluation"),
    pytest.param({"bands": [{}]}, id="invalid-bands"),
])
async def test_unverified_guided_definition_can_be_changed_without_undo(builder_model, remove, invalid_presentation):
    """Bug-16787: a legacy KPI remains editable when its old settings cannot be replayed."""
    client, prefix, target_case, _, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    saved = await client.post(prefix, json={
        "name": "Legacy revenue", "expression": "literal(125)", "business_definition": definition,
    })
    assert saved.status_code == 201, saved.text
    kpi_id = UUID(saved.json()["id"])
    path = f"{prefix}/{kpi_id}"
    async with factory() as db:
        await acquire_model_definition_lock(db, UUID(saved.json()["model_id"]))
        row = await db.get(KPI, kpi_id)
        if invalid_presentation is None:
            row.business_definition = definition
            version = (await db.execute(select(KPIVersion).where(KPIVersion.kpi_id == kpi_id))).scalar_one()
            version.snapshot = {**version.snapshot, "business_definition": definition}
        else:
            row.presentation_meta = invalid_presentation
        await db.commit()

    if remove:
        response = await client.delete(path, params={"capture_history": True})
    else:
        changes = {"expression": "literal(150)"} if invalid_presentation is None else {"presentation_meta": None}
        response = await client.patch(path, params={"capture_history": True}, json=changes)
    assert response.status_code == 200, response.text
    if remove:
        assert response.json() is None
        assert (await client.get(path)).status_code == 404
    else:
        assert response.json()["canvas_history"] is None
        if invalid_presentation is None:
            restored = await client.post(f"{path}/versions/1/revert")
            assert restored.status_code == 409, restored.text
            result = await client.post(f"{path}/evaluate?deployed_only=false")
            assert result.status_code == 200, result.text
            assert result.json()["value"] == 150
        else:
            persisted = await client.get(path)
            assert persisted.status_code == 200, persisted.text
            assert persisted.json()["presentation_meta"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("expression", "summary", "expected", "persist_scalar_id"), [
    pytest.param("literal(125)", "Updated: target_expression", (125, 125), False, id="literal"),
    pytest.param('measure("revenue") + measure("target")', "Created", (110, 190), False, id="calculation"),
    pytest.param('measure("revenue")', "Updated: target_expression", (50, 90), False, id="authored-measure"),
    pytest.param('measure("target")', "Updated: target_expression", None, False, id="embedded-measure-echo"),
    pytest.param('measure("target")', "Updated: target_expression", None, True, id="scalar-measure-echo"),
])
async def test_legacy_guided_target_reconciles_saved_expression(
    builder_model, expression, summary, expected, persist_scalar_id,
):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    payload = {"name": "Legacy target", "business_definition": definition}
    if persist_scalar_id:
        payload["target_measure_id"] = definition["target"]["measure_id"]
    created = await client.post(prefix, json=payload)
    assert created.status_code == 201, created.text
    saved = created.json()
    path = f'{prefix}/{saved["id"]}'
    async with factory() as db:
        await acquire_model_definition_lock(db, UUID(saved["model_id"]))
        row = await db.get(KPI, UUID(saved["id"]))
        # Older scalar-only edits left the guided definition unchanged.
        compiled = dict(row.business_definition["_compiled"])
        compiled.pop("target_expression", None)
        row.business_definition = {**row.business_definition, "_compiled": compiled}
        original = await db.scalar(select(KPIVersion).where(KPIVersion.kpi_id == row.id))
        original.snapshot = kpis._kpi_snapshot_dict(row)
        row.target_expression = expression
        snapshot = kpis._kpi_snapshot_dict(row)
        db.add_all([
            KPIVersion(kpi_id=row.id, version_number=2, snapshot=snapshot, change_summary=summary),
            KPIVersion(kpi_id=row.id, version_number=3, snapshot=snapshot, change_summary="Updated: description"),
        ])
        if expected is None:
            original_measure = await db.get(Measure, UUID(definition["target"]["measure_id"]))
            original_measure.name = "renamed_target"
            await db.flush()
            db.add(Measure(model_id=row.model_id, name="target", expression="SUM(revenue)", default_agg="sum"))
        await db.commit()

    filtered = {**definition, "filters": [
        {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
    ]}
    # Both editors send the effective measure ID and leave the expression to the service.
    measure = {"target_type": "measure", "target_measure_id": definition["target"]["measure_id"]}
    builder = {**measure, "business_definition": filtered}
    combined_echo = {
        **builder, "target_measure_id": None, "target_expression": expression,
        "target_value": None, "target_period": None,
    }
    filter_edit = {"business_definition": filtered}
    wizard = {**measure, "target_value": None, "target_period": None}
    for changes, index in ((builder, 0), (wizard, 1), (combined_echo, 0)):
        if expected is None:
            edited = await client.patch(path, json=changes)
            assert edited.status_code == 409, edited.text
            assert "target expression cannot be verified" in edited.json()["detail"]
        preview = await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": saved["id"], "changes": changes},
        })
        if expected is None:
            assert preview.status_code == 409, preview.text
            assert "target expression cannot be verified" in preview.json()["detail"]
        else:
            assert preview.status_code == 200, preview.text
            assert preview.json()["target"] == expected[index]
            if expression == "literal(125)":
                assert preview.json()["status"] == -1

    if expected is None:
        restored = await client.post(f"{path}/versions/2/revert")
        assert restored.status_code == 409, restored.text
        assert "target expression cannot be verified" in restored.json()["detail"]

    history = await client.get(f"{path}/versions")
    assert [version["version_number"] for version in history.json()] == [3, 2, 1]
    if expected is None:
        return

    payloads = [(wizard, expected[1]), (filter_edit, expected[0]), (builder, expected[0])]
    for payload, target in [*payloads, (None, expected[1])]:
        if payload is None:
            edited = await client.post(f"{path}/versions/2/revert")
        else:
            edited = await client.patch(path, json=payload)
        assert edited.status_code == 200, edited.text
        assert edited.json()["business_definition"]["target"]["expression"] == expression
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["target"] == target
        if expression == "literal(125)":
            assert evaluated.json()["status"] == -1


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_expression", [True, False], ids=["with-expression", "without-expression"])
async def test_legacy_target_replay_preserves_the_scalar_measure_replacement(builder_model, echo_expression):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    original_id = definition["target"]["measure_id"]
    replacement_id = definition["formula"]["measure_id"]
    created = await client.post(prefix, json={
        "name": "Legacy measure replacement", "business_definition": definition,
        "target_measure_id": original_id,
    })
    assert created.status_code == 201, created.text
    saved = created.json()
    path = f'{prefix}/{saved["id"]}'
    expression = 'measure("revenue")'
    async with factory() as db:
        await acquire_model_definition_lock(db, UUID(saved["model_id"]))
        row = await db.get(KPI, UUID(saved["id"]))
        # Store the scalar-only edit and version while keeping the embedded target.
        compiled = dict(row.business_definition["_compiled"])
        compiled.pop("target_expression", None)
        row.business_definition = {**row.business_definition, "_compiled": compiled}
        row.target_measure_id = UUID(replacement_id)
        row.target_expression = expression
        db.add(KPIVersion(
            kpi_id=row.id, version_number=2, snapshot=kpis._kpi_snapshot_dict(row),
            change_summary="Updated: target_measure_id, target_expression",
        ))
        await db.commit()

    replay = {
        "business_definition": {**saved["business_definition"], "filters": [
            {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
        ], "target": {**saved["business_definition"]["target"], "expression": None}},
        "target_type": "measure", "target_measure_id": None,
        **({"target_expression": expression} if echo_expression else {}),
        "target_value": None, "target_period": None,
    }

    async def preview(changes):
        return await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": saved["id"], "changes": changes},
        })

    result = await preview(replay)
    assert result.status_code == 200, result.text
    assert result.json()["target"] == 50
    ambiguous = {**replay, "target_measure_id": original_id}
    for refused in (await preview(ambiguous), await client.patch(path, json=ambiguous)):
        assert refused.status_code == 409, refused.text
    history = await client.get(f"{path}/versions")
    assert [version["version_number"] for version in history.json()] == [2, 1]

    edited = await client.patch(path, json=replay)
    assert edited.status_code == 200, edited.text
    assert edited.json()["business_definition"]["target"] == {"type": "measure", "measure_id": replacement_id}
    assert edited.json()["target_measure_id"] == replacement_id
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["target"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("authored_expression", [None, "literal(125)"], ids=["guided", "authored"])
async def test_restore_uses_saved_value_identity_for_single_and_batch(builder_model, authored_expression):
    client, prefix, target_case, _, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    created = await client.post(prefix, json={
        "name": "Historical revenue", "business_definition": definition,
        **({"expression": authored_expression} if authored_expression else {}),
    })
    assert created.status_code == 201, created.text
    saved = created.json()
    path = f'{prefix}/{saved["id"]}'
    async with factory() as db:
        model_id = UUID(saved["model_id"])
        await acquire_model_definition_lock(db, model_id)
        model = await db.get(Model, model_id)
        original = await db.get(Measure, UUID(definition["formula"]["measure_id"]))
        old_name = original.name
        original.name = "renamed_revenue"
        original.expression = "SUM(renamed_revenue)"
        await db.execute(text(f'ALTER TABLE "{model.slug}" RENAME COLUMN revenue TO renamed_revenue'))
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN revenue numeric GENERATED ALWAYS AS (target) STORED'))
        await db.flush()
        db.add(Measure(model_id=model_id, name=old_name, expression="SUM(revenue)", default_agg="sum"))
        await db.commit()

    # A client can echo the old value expression during a target or display edit.
    wizard_changes = {
        "target_type": "measure",
        "target_measure_id": definition["target"]["measure_id"],
        "target_value": None, "target_period": None,
    }
    wizard_save = await client.patch(path, json={**wizard_changes, "expression": saved["expression"]})
    assert wizard_save.status_code == 200, wizard_save.text
    expected = 125 if authored_expression else 90
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["value"] == expected

    edited = await client.patch(path, json={**wizard_changes, "expression": "literal(30)"})
    assert edited.status_code == 200, edited.text
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["value"] == 30
    for version in (2, 1):
        restored = await client.post(f"{path}/versions/{version}/revert")
        assert restored.status_code == 200, restored.text
        single = await client.post(f"{path}/evaluate?deployed_only=false")
        assert single.status_code == 200, single.text
        batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": [saved["id"]]})
        assert batch.status_code == 200, batch.text
        result, = batch.json()["results"]
        for evaluation in (single.json(), result):
            assert evaluation["value"] == expected

    new_formula = {**definition["formula"], "measure_id": definition["target"]["measure_id"]}
    select_target_measure = {
        "business_definition": {**definition, "formula": new_formula},
        "expression": restored.json()["expression"],
    }
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={
        "edit": {"kpi_id": saved["id"], "changes": select_target_measure},
    })
    assert preview.status_code == 200, preview.text
    assert preview.json()["value"] == 100
    updated = await client.patch(path, json=select_target_measure)
    assert updated.status_code == 200, updated.text
    history = await client.get(f"{path}/versions")
    assert history.status_code == 200, history.text
    version = history.json()[0]["version_number"]
    edited = await client.patch(path, json={"expression": "literal(30)"})
    assert edited.status_code == 200, edited.text
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["value"] == 30
    restored = await client.post(f"{path}/versions/{version}/revert")
    assert restored.status_code == 200, restored.text
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["value"] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_null_id", [False, True], ids=["explicit-id", "null-id"])
@pytest.mark.parametrize("use_definition", [False, True], ids=["scalar", "combined"])
async def test_regenerated_measure_target_retains_its_binding_after_another_rename(
    builder_model, use_definition, echo_null_id,
):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    measure_id = definition["target"]["measure_id"]
    created = await client.post(prefix, json={"name": "Renamed target", "business_definition": definition})
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    model_id = UUID(created.json()["model_id"])

    async def rename_and_reuse(old_name, new_name):
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            original = await db.get(Measure, UUID(measure_id))
            original.name = new_name
            original.expression = f"SUM({new_name})"
            await db.execute(text(f'ALTER TABLE "{model.slug}" RENAME COLUMN {old_name} TO {new_name}'))
            await db.execute(text(
                f'ALTER TABLE "{model.slug}" ADD COLUMN {old_name} numeric GENERATED ALWAYS AS (revenue) STORED'
            ))
            await db.flush()
            db.add(Measure(model_id=model_id, name=old_name, expression="SUM(revenue)", default_agg="sum"))
            await db.commit()

    await rename_and_reuse("target", "renamed_target")
    changes = {"target_type": "measure", "target_measure_id": None if echo_null_id else measure_id}
    if use_definition:
        changes["business_definition"] = {**definition, "filters": [
            {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
        ]}
    preview_path = f"{prefix}/evaluate-adhoc"
    regenerated = {**changes, "target_expression": 'measure("renamed_target")'}
    expected_target = 60 if use_definition else 100
    if echo_null_id:
        # An editor can generate the current name in preview and submit it after a rename.
        preview = await client.post(preview_path, json={"edit": {"kpi_id": kpi_id, "changes": regenerated}})
        assert preview.status_code == 200, preview.text
        assert preview.json()["target"] == expected_target
        await rename_and_reuse("renamed_target", "final_target")
        refused_preview = await client.post(preview_path, json={"edit": {"kpi_id": kpi_id, "changes": regenerated}})
        refused_edit = await client.patch(path, json=regenerated)
        for response in (refused_preview, refused_edit):
            assert response.status_code == 409, response.text
        history = await client.get(f"{path}/versions")
        assert [version["version_number"] for version in history.json()] == [1]
        changes["target_expression"] = created.json()["target_expression"]
    else:
        ambiguous = {**changes, "target_expression": 'measure("revenue")'}
        if use_definition:
            ambiguous["target_measure_id"] = definition["formula"]["measure_id"]
        refused_preview = await client.post(preview_path, json={"edit": {"kpi_id": kpi_id, "changes": ambiguous}})
        refused_edit = await client.patch(path, json=ambiguous)
        for response in (refused_preview, refused_edit):
            assert response.status_code == 409, response.text
        changes = regenerated
    saved = await client.patch(path, json=changes)
    assert saved.status_code == 200, saved.text
    assert saved.json()["business_definition"]["target"] == definition["target"]

    if not echo_null_id:
        await rename_and_reuse("renamed_target", "final_target")
    changes["target_expression"] = saved.json()["target_expression"]
    preview = await client.post(preview_path, json={"edit": {"kpi_id": kpi_id, "changes": changes}})
    assert preview.status_code == 200, preview.text
    assert preview.json()["target"] == expected_target
    restored = await client.post(f"{path}/versions/2/revert")
    assert restored.status_code == 200, restored.text
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["target"] == expected_target


@pytest.mark.asyncio
async def test_expression_backed_measure_target_survives_deleting_unbound_measure(builder_model):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    measure_id = definition["target"]["measure_id"]
    created = await client.post(prefix, json={
        "name": "Expression target", "business_definition": definition, "target_measure_id": measure_id,
    })
    assert created.status_code == 201, created.text
    saved = created.json()
    path = f'{prefix}/{saved["id"]}'
    edited = await client.patch(path, json={"target_measure_id": None, "target_expression": "literal(125)"})
    assert edited.status_code == 200, edited.text
    async with factory() as db:
        await acquire_model_definition_lock(db, UUID(saved["model_id"]))
        await db.delete(await db.get(Measure, UUID(measure_id)))
        await db.commit()

    filtered = {**edited.json()["business_definition"], "filters": [
        {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
    ]}
    for payload, expected_value in (({"business_definition": filtered}, 50), (None, 90)):
        if payload is None:
            response = await client.post(f"{path}/versions/2/revert")
        else:
            response = await client.patch(path, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["target_measure_id"] is None
        assert response.json()["business_definition"]["target"] == {"type": "measure", "expression": "literal(125)"}
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert (evaluated.json()["value"], evaluated.json()["target"]) == (expected_value, 125)


@pytest.mark.asyncio
@pytest.mark.parametrize("authored_target", ["9007199254740993.125", "9007199254740993125e-3"])
async def test_reverting_identical_guided_exact_target_keeps_certification(builder_model, authored_target):
    client, prefix, target_case, _, _ = builder_model
    exact = "9007199254740993.125"
    definition = {
        **target_case["patched"]["business_definition"],
        "target": {"type": "static", "value": authored_target},
    }
    created = await client.post(prefix, json={"name": "Exact guided target", "business_definition": definition})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    certified = await client.post(f"{path}/certify", json={})
    assert certified.status_code == 200, certified.text
    assert certified.json()["certification_status"] == "certified"

    restored = await client.post(f"{path}/versions/1/revert")
    assert restored.status_code == 200, restored.text
    assert restored.json()["target_value"] == exact
    assert restored.json()["certification_status"] == "certified"

    # The editors resend every field on save. A save that changes no value
    # writes nothing: the KPI stays certified, gets no version and keeps its
    # update time.
    saved = restored.json()
    versions = await client.get(f"{path}/versions")
    resent = await client.patch(path, json={field: saved[field] for field in (
        "name", "display_name", "description", "display_folder", "direction", "trend_period",
        "format_token", "unit_label", "null_display_value", "indicator_type", "snapshot_frequency",
    )})
    assert resent.status_code == 200, resent.text
    assert resent.json()["certification_status"] == "certified"
    assert resent.json()["updated_at"] == saved["updated_at"]
    assert len((await client.get(f"{path}/versions")).json()) == len(versions.json())


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "sent", "status", "new_rows"), [
    ("", {}, "certified", 0),
    (None, {}, "certified", 0),
    ("Net revenue", {"description": None}, "draft", 1),
])
async def test_editor_save_keeps_empty_optional_text_and_clears_filled_text(
    builder_model, stored, sent, status, new_rows,
):
    """The editors leave out an optional field that was already empty, so a
    stored '' or NULL stays as it is and the
    certified KPI keeps its certification, versions and audit trail. Clearing a
    filled field sends NULL, which is stored and demotes and versions the KPI
    (Bug-17933, Bug-14552, Bug-14551)."""
    client, prefix, target_case, _, factory = builder_model
    created = await client.post(prefix, json={
        "name": "Described", "description": stored,
        "business_definition": target_case["patched"]["business_definition"],
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    certified = await client.post(f"{path}/certify", json={})
    assert certified.status_code == 200, certified.text

    async def update_audits():
        async with factory() as db:
            return len((await db.execute(select(AuditEvent.id).where(
                AuditEvent.target_id == UUID(kpi_id), AuditEvent.action == "kpi.update",
            ))).all())

    versions = len((await client.get(f"{path}/versions")).json())
    audits = await update_audits()
    saved = certified.json()
    saved_form = {field: saved[field] for field in (
        "name", "display_name", "direction", "trend_period", "null_display_value", "indicator_type",
    )}
    response = await client.patch(path, json={**saved_form, **sent})
    assert response.status_code == 200, response.text

    stored_kpi = (await client.get(path)).json()
    assert stored_kpi["description"] == (stored if not sent else None)
    assert stored_kpi["certification_status"] == status
    assert len((await client.get(f"{path}/versions")).json()) == versions + new_rows
    assert await update_audits() == audits + new_rows


@pytest.mark.asyncio
async def test_scalar_measure_replacement_uses_guided_closing_balance_for_single_and_batch(builder_model):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    async with factory() as db:
        region = await db.get(Dimension, UUID(region_id))
        await acquire_model_definition_lock(db, region.model_id)
        model = await db.get(Model, region.model_id)
        day = Dimension(model_id=model.id, name="order_day", is_time_dim=True)
        closing_target = Measure(
            model_id=model.id, name="closing_target", expression="SUM(closing_target)", default_agg="sum",
        )
        db.add_all([day, closing_target])
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN order_day date, ADD COLUMN closing_target numeric'))
        await db.execute(text(f"""
            UPDATE "{model.slug}" SET
                order_day = CASE region WHEN 'EMEA' THEN DATE '2024-04-01' ELSE DATE '2024-04-02' END,
                closing_target = CASE region WHEN 'EMEA' THEN 100 ELSE 35 END
        """))
        await db.commit()

    created = await client.post(prefix, json={
        "name": "Closing balance", "business_definition": definition,
        "time_dimension_id": str(day.id), "calc_agg_mode": "semi_additive",
        "at_grain": "day", "non_additive_agg": "last",
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    changes = {"target_measure_id": str(closing_target.id)}

    async def preview(patch, **settings):
        response = await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": kpi_id, "changes": patch}, **settings,
        })
        assert response.status_code == 200, response.text
        result = response.json()
        return result["value"], result["target"], result["status"]

    assert await preview(changes) == (40, 35, 1)
    edited = await client.patch(path, json=changes)
    assert edited.status_code == 200, edited.text
    single = await client.post(f"{path}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": [kpi_id]})
    assert batch.status_code == 200, batch.text
    result, = batch.json()["results"]
    for candidate in (single.json(), result):
        assert (candidate["value"], candidate["target"], candidate["status"]) == (40, 35, 1)

    opening = {**changes, "non_additive_agg": "first"}
    assert await preview(opening, non_additive_agg="last") == (50, 100, -1)
    edited = await client.patch(path, json=opening)
    assert edited.status_code == 200, edited.text
    single = await client.post(f"{path}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    assert (single.json()["value"], single.json()["target"], single.json()["status"]) == (50, 100, -1)


@pytest.mark.asyncio
async def test_guided_writes_reject_incomplete_targets_and_allow_explicit_removal(builder_model):
    client, prefix, target_case, _, _ = builder_model
    definition = target_case["patched"]["business_definition"]
    created = await client.post(prefix, json={"name": "Revenue", "business_definition": definition})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'

    for kind, required in (("static", "target.value"), ("measure", "target.measure_id"),
                           ("expression", "target.expression")):
        payload = {**definition, "target": {"type": kind}}
        rejected_create = await client.post(prefix, json={
            "name": "Incomplete", "business_definition": payload, "target_type": kind,
        })
        rejected_edit = await client.patch(path, json={"business_definition": payload, "target_type": kind})
        for response in (rejected_create, rejected_edit):
            assert response.status_code == 400, response.text
            assert any(required in error for error in response.json()["detail"]["errors"])

    removed = await client.patch(path, json={
        "business_definition": {**definition, "target": {"type": "measure"}}, "target_type": None,
    })
    assert removed.status_code == 200, removed.text
    response = await client.post(f"{path}/evaluate?deployed_only=false")
    assert response.status_code == 200, response.text
    assert (response.json()["value"], response.json()["target"], response.json()["status"]) == (90, None, None)
    versions = await client.get(f"{path}/versions")
    assert versions.status_code == 200, versions.text
    assert [item["version_number"] for item in versions.json()] == [2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("starts_guided", "ends_guided"), [
    pytest.param(False, False, id="direct"),
    pytest.param(True, True, id="guided"),
    pytest.param(False, True, id="direct-to-guided"),
])
@pytest.mark.parametrize("target", [120, None], ids=["static", "removed"])
async def test_edit_replaces_the_previous_target(builder_model, starts_guided, ends_guided, target):
    """An expression target stops contributing after changing the target type."""
    client, prefix, target_case, _, _ = builder_model
    definition = target_case["patched"]["business_definition"]
    measure_id = definition["target"]["measure_id"]
    created = await client.post(prefix, json={
        "name": "Revenue target",
        "expression": 'measure("revenue")',
        "target_type": "measure",
        "target_measure_id": measure_id,
        "target_expression": 'measure("target")',
        **({"business_definition": definition} if starts_guided else {}),
    })
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    evaluate = f"{path}/evaluate?deployed_only=false"
    changed_description = await client.patch(path, json={"description": "Revenue by region"})
    assert changed_description.status_code == 200, changed_description.text
    previous = await client.post(evaluate)
    assert previous.status_code == 200, previous.text
    assert previous.json()["target"] == 100

    if ends_guided:
        updated_definition = {key: value for key, value in definition.items() if key != "target"}
        if target is not None:
            updated_definition["target"] = {"type": "static", "value": target}
        updates = {"business_definition": updated_definition}
    elif target is None:
        updates = {"target_type": "none"}
    else:
        updates = {"target_type": "static", "target_value": target}

    patched = await client.patch(path, json=updates)
    assert patched.status_code == 200, patched.text
    response = await client.post(evaluate)
    assert response.status_code == 200, response.text
    assert response.json()["target"] == target
    assert patched.json()["target_expression"] is None
    assert patched.json()["target_measure_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [120, None], ids=["static", "removed"])
async def test_revert_uses_the_saved_target_type(builder_model, target):
    client, prefix, target_case, _, factory = builder_model
    created = await client.post(prefix, json={
        "name": "Historical target",
        "expression": 'measure("revenue")',
        "target_type": "static" if target is not None else None,
        "target_value": target,
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    async with factory() as db:
        version = await db.scalar(select(KPIVersion).where(
            KPIVersion.kpi_id == UUID(kpi_id), KPIVersion.version_number == 1,
        ))
        version.snapshot = {
            **version.snapshot,
            "target_expression": 'measure("target")',
            "target_measure_id": target_case["patched"]["business_definition"]["target"]["measure_id"],
        }
        await db.commit()

    updated = await client.patch(path, json={"target_type": "expression", "target_expression": "literal(30)"})
    assert updated.status_code == 200, updated.text
    reverted = await client.post(f"{path}/versions/1/revert")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["target_expression"] is None
    assert reverted.json()["target_measure_id"] is None

    single = await client.post(f"{path}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    assert (single.json()["value"], single.json()["target"]) == (90, target)
    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": [kpi_id]})
    assert batch.status_code == 200, batch.text
    result, = batch.json()["results"]
    assert (result["value"], result["target"]) == (90, target)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "static_value", "expected_target", "expected_status"),
    [(None, 120, None, None), ("static", 120, 120, -1), ("expression", 120, 30, 1)],
    ids=["removed", "static", "expression"],
)
async def test_saved_target_type_controls_draft_and_published_evaluation(
    builder_with_binding, kind, static_value, expected_target, expected_status,
):
    client, prefix, target_case, _, factory = builder_with_binding
    created = await client.post(prefix, json={
        "name": "Revenue target",
        "business_definition": target_case["patched"]["business_definition"],
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    target_measure_id = UUID(target_case["patched"]["business_definition"]["target"]["measure_id"])

    async with factory() as db:
        kpi = await db.get(KPI, UUID(kpi_id))
        kpi.target_type = kind
        kpi.target_expression = "literal(30)"
        kpi.target_value = static_value
        kpi.target_measure_id = target_measure_id
        kpi.target_period = "year"
        kpi.is_deployed = True
        model_id = kpi.model_id
        await db.commit()

    for deployed_only in ("false", "true"):
        if deployed_only == "true":
            async with factory() as db:
                snapshot = await snapshot_model(model_id, db)
                version = ModelVersion(model_id=model_id, version_number=1, created_by="test", snapshot_json=snapshot)
                db.add(version)
                await db.flush()
                model = await db.get(Model, model_id)
                model.deployed_version_id = version.id
                await db.commit()
        if kind != "expression":
            definition = await client.get(f"{prefix}/{kpi_id}")
            assert definition.status_code == 200, definition.text
            body = definition.json()
            assert body["target_expression"] is None
            assert body["target_measure_id"] is None
            assert body["target_period"] is None
            expected = {"type": "static", "value": expected_target} if kind == "static" else None
            assert body["business_definition"].get("target") == expected
        single = await client.post(f"{prefix}/{kpi_id}/evaluate?deployed_only={deployed_only}")
        assert single.status_code == 200, single.text
        batch = await client.post(
            f"{prefix}/evaluate-batch?deployed_only={deployed_only}",
            json={"kpi_ids": [kpi_id]},
        )
        assert batch.status_code == 200, batch.text
        result, = batch.json()["results"]
        for body in (single.json(), result):
            assert (body["value"], body["target"], body["status"]) == (90, expected_target, expected_status)


@pytest.mark.asyncio
@pytest.mark.parametrize("editor", ["wizard", "rest"])
@pytest.mark.parametrize("target", [120, None], ids=["static", "removed"])
async def test_revert_guided_kpi_after_replacing_and_deleting_its_target(builder_model, editor, target):
    client, prefix, target_case, region_id, factory = builder_model
    definition = {
        **target_case["patched"]["business_definition"],
        "filters": [{"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]}],
    }
    former_target = definition["target"]
    created = await client.post(prefix, json={
        "name": "Revenue by region", "business_definition": definition,
        "target_type": "measure", "target_measure_id": former_target["measure_id"],
        "target_expression": 'measure("target")',
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    if editor == "wizard":
        updates = {
            "expression": created.json()["expression"],
            "target_type": "static" if target is not None else None,
            "target_value": str(target) if target is not None else None,
            "target_expression": None,
            "target_measure_id": None,
            "target_period": None,
        }
    elif target is None:
        updates = {"target_type": "none"}
    else:
        updates = {"target_type": "static", "target_value": target}
    edited = await client.patch(path, json=updates)
    assert edited.status_code == 200, edited.text
    expected_target = {"type": "static", "value": target} if target is not None else None
    assert edited.json()["business_definition"].get("target") == expected_target

    evaluate = f"{path}/evaluate?deployed_only=false"
    if editor == "wizard":
        undo = {field: created.json()[field] for field in updates}
        replacement = (target, -1 if target is not None else None)
        for payload, saved, region, filtered_result in (
            (None, replacement, "APAC", (40, *replacement)),
            (undo, (40, 1), "EMEA", (50, 60, 0)),
            (updates, replacement, "APAC", (40, *replacement)),
        ):
            if payload is not None:
                edited = await client.patch(path, json=payload)
                assert edited.status_code == 200, edited.text
            result = await client.post(evaluate)
            assert result.status_code == 200, result.text
            assert (result.json()["target"], result.json()["status"]) == saved
            filtered = {**edited.json()["business_definition"], "filters": [
                {"dimension_id": region_id, "operator": "eq", "values": [region]},
            ]}
            filtered_edit = await client.patch(path, json={"business_definition": filtered})
            assert filtered_edit.status_code == 200, filtered_edit.text
            result = await client.post(evaluate)
            assert result.status_code == 200, result.text
            assert (result.json()["value"], result.json()["target"], result.json()["status"]) == filtered_result

    current = await client.patch(path, json={
        "business_definition": None, "target_type": "expression",
        "target_expression": "literal(30)", "target_value": None,
    })
    assert current.status_code == 200, current.text
    async with factory() as db:
        await db.delete(await db.get(Measure, UUID(former_target["measure_id"])))
        await db.commit()

    evaluated = await client.post(evaluate)
    assert evaluated.status_code == 200, evaluated.text
    assert (evaluated.json()["value"], evaluated.json()["target"]) == (90, 30)

    refused = await client.post(f"{path}/versions/1/revert")
    assert refused.status_code == 400, refused.text

    for legacy in (False, True):
        if legacy:
            # Historical snapshots can retain the original guided target despite the scalar edit.
            async with factory() as db:
                version = await db.scalar(select(KPIVersion).where(
                    KPIVersion.kpi_id == UUID(kpi_id), KPIVersion.version_number == 2,
                ))
                version.snapshot = {
                    **version.snapshot,
                    "business_definition": {**version.snapshot["business_definition"], "target": former_target},
                    "target_expression": 'measure("target")',
                }
                await db.commit()
        reverted = await client.post(f"{path}/versions/2/revert")
        assert reverted.status_code == 200, reverted.text
        assert reverted.json()["business_definition"].get("target") == expected_target
        assert reverted.json()["business_definition"]["filters"] == definition["filters"]
        evaluated = await client.post(evaluate)
        assert evaluated.status_code == 200, evaluated.text
        assert (evaluated.json()["value"], evaluated.json()["target"]) == (50, target)


@pytest.mark.asyncio
@pytest.mark.parametrize("target_type", ["measure", "expression", "prior_period"])
async def test_revert_replaced_dynamic_target_after_former_measure_is_deleted(builder_model, target_type):
    client, prefix, target_case, region_id, factory = builder_model
    definition = target_case["patched"]["business_definition"]
    former_target = definition["target"]
    created = await client.post(prefix, json={
        "name": "Regional revenue", "business_definition": definition,
        "target_type": "measure", "target_measure_id": former_target["measure_id"],
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    updates = {"target_type": target_type}
    expected_target = {"type": target_type}
    if target_type == "measure":
        updates["target_measure_id"] = definition["formula"]["measure_id"]
        expected_target["measure_id"] = updates["target_measure_id"]
    else:
        updates["target_expression"] = expected_target["expression"] = "literal(45)"
        if target_type == "prior_period":
            updates["target_period"] = expected_target["period"] = "quarter"

    updated = await client.patch(path, json=updates)
    assert updated.status_code == 200, updated.text
    assert updated.json()["business_definition"]["target"] == expected_target

    filtered = {**updated.json()["business_definition"], "filters": [
        {"dimension_id": region_id, "operator": "eq", "values": ["EMEA"]},
    ]}
    edited = await client.patch(path, json={"business_definition": filtered})
    assert edited.status_code == 200, edited.text
    current = await client.patch(path, json={"target_type": "none"})
    assert current.status_code == 200, current.text
    async with factory() as db:
        await db.delete(await db.get(Measure, UUID(former_target["measure_id"])))
        await db.commit()

    refused = await client.post(f"{path}/versions/1/revert")
    assert refused.status_code == 400, refused.text
    for legacy in (False, True):
        if legacy:
            async with factory() as db:
                version = await db.scalar(select(KPIVersion).where(
                    KPIVersion.kpi_id == UUID(kpi_id), KPIVersion.version_number == 3,
                ))
                version.snapshot = {
                    **version.snapshot,
                    "business_definition": {**version.snapshot["business_definition"], "target": former_target},
                }
                await db.commit()
        restored = await client.post(f"{path}/versions/3/revert")
        assert restored.status_code == 200, restored.text
        assert restored.json()["business_definition"]["target"] == expected_target
        assert restored.json()["target_period"] == updates.get("target_period")
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["value"] == 50
        assert evaluated.json()["target"] == (50 if target_type == "measure" else 45)
        assert evaluated.json()["status"] == 1

    if target_type == "prior_period":
        # This expression has no editable period of its own.
        edited = await client.patch(path, json={"target_period": "year"})
        assert edited.status_code == 200, edited.text
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["target"] == 45


@pytest.mark.asyncio
async def test_revert_uses_the_saved_window_date_when_calculation_dimension_is_null(builder_model_on_fixed_day):
    client, prefix, target_case, region_id, factory = builder_model_on_fixed_day
    async with factory() as db:
        region = await db.get(Dimension, UUID(region_id))
        await acquire_model_definition_lock(db, region.model_id)
        model = await db.get(Model, region.model_id)
        model.fiscal_year_start_month = 4
        dimension = Dimension(model_id=region.model_id, name="order_day", is_time_dim=True)
        db.add(dimension)
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN order_day date'))
        await db.execute(text(f"""
            UPDATE "{model.slug}" SET order_day =
                CASE region WHEN 'EMEA' THEN DATE '2024-04-01' ELSE DATE '2024-03-31' END
        """))
        await db.commit()
        dimension_id = str(dimension.id)

    time_window = {"dimension_id": dimension_id, "preset": "this_year"}
    definition = {**target_case["saved"]["business_definition"], "time_window": time_window}
    created = await client.post(prefix, json={"name": "Dated revenue", "business_definition": definition})
    assert created.status_code == 201, created.text
    assert created.json()["time_dimension_id"] == dimension_id
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    async with factory() as db:
        version = (await db.execute(select(KPIVersion).where(
            KPIVersion.kpi_id == UUID(kpi_id), KPIVersion.version_number == 1,
        ))).scalar_one()
        assert version.snapshot["time_dimension_id"] == dimension_id
        version.snapshot = {**version.snapshot, "time_dimension_id": None}
        await db.commit()

    edited = await client.patch(path, json={"business_definition": None, "time_dimension_id": None})
    assert edited.status_code == 200, edited.text
    evaluate = f"{path}/evaluate?deployed_only=false"
    current = await client.post(evaluate)
    assert current.status_code == 200, current.text
    assert current.json()["value"] == 90

    # The next saved version stores the restored binding as a JSON string.
    for version_number in (1, 3):
        reverted = await client.post(f"{path}/versions/{version_number}/revert")
        assert reverted.status_code == 200, reverted.text
        assert reverted.json()["time_dimension_id"] == dimension_id
        assert reverted.json()["business_definition"]["time_window"] == time_window

    restored = await client.post(evaluate)
    assert restored.status_code == 200, restored.text
    assert restored.json()["value"] == 50

    prior = await client.patch(path, json={"target_type": "prior_period", "target_period": "year"})
    assert prior.status_code == 200, prior.text
    assert prior.json()["target_expression"] is None
    filtered = {**prior.json()["business_definition"], "filters": [
        {"dimension_id": region_id, "operator": "in", "values": ["EMEA", "APAC"]},
    ]}
    edited = await client.patch(path, json={"business_definition": filtered})
    assert edited.status_code == 200, edited.text
    assert edited.json()["target_expression"] is None
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={"business_definition": filtered})
    assert preview.status_code == 200, preview.text
    evaluated = await client.post(evaluate)
    assert evaluated.status_code == 200, evaluated.text
    for result in (preview.json(), evaluated.json()):
        assert (result["value"], result["target"], result["status"]) == (50, 40, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("target_type, target_value", [("static", 120), (None, None)], ids=["static", "none"])
async def test_formula_kpi_rejects_inactive_targets_on_create_and_ignores_legacy_edges(
    builder_model, target_type, target_value,
):
    client, prefix, target_case, _, factory = builder_model
    measure_id = target_case["patched"]["business_definition"]["target"]["measure_id"]

    peer = await client.post(prefix, json={"name": "Peer", "expression": 'measure("revenue")'})
    assert peer.status_code == 201, peer.text
    peer_id = peer.json()["id"]

    payload = {
        "name": "Formula target",
        "expression": 'measure("revenue")',
        "target_type": target_type,
        "target_value": target_value,
    }
    refused = await client.post(prefix, json={
        **payload,
        "target_measure_id": measure_id,
        "target_expression": 'kpi("Peer")',
        "target_period": "quarter",
    })
    assert refused.status_code == 400, refused.text
    assert all(field in refused.json()["detail"] for field in (
        "target_measure_id", "target_expression", "target_period",
    ))

    guided = await client.post(prefix, json={
        "name": "Guided target",
        "business_definition": target_case["saved"]["business_definition"],
        "target_type": target_type,
        "target_value": target_value,
        "target_expression": 'kpi("Peer")',
    })
    assert guided.status_code == 400, guided.text
    assert "target_expression" in guided.json()["detail"]
    nested = await client.post(prefix, json={
        "name": "Guided target",
        "business_definition": {
            **target_case["saved"]["business_definition"],
            "target": {"type": target_type or "none", "value": target_value, "expression": 'kpi("Peer")'},
        },
    })
    assert nested.status_code == 400, nested.text
    assert "business_definition.target.expression" in nested.json()["detail"]

    created = await client.post(prefix, json=payload)
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"

    fetched = await client.get(path)
    assert fetched.status_code == 200, fetched.text
    for body in (created.json(), fetched.json()):
        assert body["target_type"] == target_type
        assert body["target_value"] == target_value
        assert body["target_measure_id"] is None
        assert body["target_expression"] is None
        assert body["target_period"] is None

    # Partial PATCH omitting target_type must not write an inactive target expression.
    patched = await client.patch(path, json={"target_expression": 'kpi("Peer")', "target_period": "year"})
    assert patched.status_code == 200, patched.text
    after_patch = await client.get(path)
    assert after_patch.status_code == 200, after_patch.text
    for body in (patched.json(), after_patch.json()):
        assert body["target_type"] == target_type
        assert body["target_value"] == target_value
        assert body["target_measure_id"] is None
        assert body["target_expression"] is None
        assert body["target_period"] is None

    async with factory() as db:
        row = await db.get(KPI, UUID(kpi_id))
        assert row.target_measure_id is None
        assert row.target_expression is None
        assert row.target_period is None

    # Editing Peer to reference this KPI succeeds because no inactive target edge exists.
    peer_edit = await client.patch(f"{prefix}/{peer_id}", json={"expression": 'kpi("Formula target")'})
    assert peer_edit.status_code == 200, peer_edit.text

    # Even if an existing row carries a stale inactive target expression, cycle checks ignore it.
    async with factory() as db:
        row = await db.get(KPI, UUID(kpi_id))
        row.target_expression = 'kpi("Peer")'
        await db.commit()

    peer_reedit = await client.patch(
        f"{prefix}/{peer_id}",
        json={"expression": 'kpi("Formula target") + literal(1)'},
    )
    assert peer_reedit.status_code == 200, peer_reedit.text

    composite_parent = await client.post(prefix, json={
        "name": "Score parent", "kpi_type": "composite", "expression": "literal(0)",
    })
    assert composite_parent.status_code == 201, composite_parent.text
    async with factory() as db:
        row = await db.get(KPI, UUID(kpi_id))
        row.target_expression = 'kpi("Score parent")'
        await db.commit()
    parent_attach = await client.patch(path, json={"parent_kpi_id": composite_parent.json()["id"]})
    assert parent_attach.status_code == 200, parent_attach.text
    assert parent_attach.json()["target_expression"] is None

    # Switching a formula KPI from measure target to prior_period clears the previous expression.
    as_measure = await client.patch(path, json={
        "parent_kpi_id": None,
        "target_type": "measure",
        "target_measure_id": measure_id,
        "target_expression": 'measure("target")',
    })
    assert as_measure.status_code == 200, as_measure.text
    assert as_measure.json()["target_expression"] == 'measure("target")'
    as_prior = await client.patch(path, json={"target_type": "prior_period", "target_period": "quarter"})
    assert as_prior.status_code == 200, as_prior.text
    assert as_prior.json()["target_type"] == "prior_period"
    assert as_prior.json()["target_period"] == "quarter"
    assert as_prior.json()["target_measure_id"] is None
    assert as_prior.json()["target_expression"] is None


@pytest.mark.asyncio
async def test_formula_kpi_target_replacement_clears_stale_companion_fields(builder_model):
    client, prefix, target_case, _, factory = builder_model
    revenue_id = target_case["measures"][0]["id"]
    target_id = target_case["measures"][1]["id"]

    created = await client.post(prefix, json={
        "name": "Formula measure replacement",
        "expression": "literal(95)",
        "target_type": "measure",
        "target_measure_id": target_id,
        "target_expression": 'measure("target")',
    })
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"

    before = await client.post(f"{path}/evaluate?deployed_only=false")
    assert before.status_code == 200, before.text
    assert (before.json()["value"], before.json()["target"], before.json()["status"]) == (95, 100, 0)

    # Replacing only target_measure_id clears the previous target_expression so evaluation uses the new measure.
    replaced = await client.patch(path, json={"target_measure_id": revenue_id})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["target_measure_id"] == revenue_id
    assert replaced.json()["target_expression"] is None
    async with factory() as db:
        row = await db.get(KPI, UUID(kpi_id))
        assert str(row.target_measure_id) == revenue_id
        assert row.target_expression is None

    single = await client.post(f"{path}/evaluate?deployed_only=false")
    assert single.status_code == 200, single.text
    assert (single.json()["value"], single.json()["target"], single.json()["status"]) == (95, 90, 1)

    batch = await client.post(f"{prefix}/evaluate-batch?deployed_only=false", json={"kpi_ids": [kpi_id]})
    assert batch.status_code == 200, batch.text
    batch_item = batch.json()["results"][0]
    assert (batch_item["value"], batch_item["target"], batch_item["status"]) == (95, 90, 1)

    # Replacing only target_expression on a measure target clears the stale target_measure_id.
    by_expr = await client.patch(path, json={"target_expression": 'measure("target")'})
    assert by_expr.status_code == 200, by_expr.text
    assert by_expr.json()["target_measure_id"] is None
    assert by_expr.json()["target_expression"] == 'measure("target")'
    async with factory() as db:
        row = await db.get(KPI, UUID(kpi_id))
        assert row.target_measure_id is None
        assert row.target_expression == 'measure("target")'

    re_eval = await client.post(f"{path}/evaluate?deployed_only=false")
    assert re_eval.status_code == 200, re_eval.text
    assert (re_eval.json()["value"], re_eval.json()["target"], re_eval.json()["status"]) == (95, 100, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("guided", [False, True], ids=["formula", "guided"])
@pytest.mark.parametrize("authored", [False, True], ids=["implicit", "authored"])
async def test_editing_prior_period_keeps_the_target_calculation(builder_model_on_fixed_day, guided, authored):
    client, prefix, target_case, region_id, factory = builder_model_on_fixed_day
    async with factory() as db:
        region = await db.get(Dimension, UUID(region_id))
        model = await db.get(Model, region.model_id)
        await acquire_model_definition_lock(db, model.id)
        dimension = Dimension(model_id=model.id, name="order_day", is_time_dim=True)
        db.add(dimension)
        await db.execute(text(f'ALTER TABLE "{model.slug}" ADD COLUMN order_day date'))
        await db.execute(text(f"""UPDATE "{model.slug}" SET order_day = DATE '2024-08-01'"""))
        await db.execute(text(f"""
            INSERT INTO "{model.slug}" VALUES
                (10, 80, 'EMEA', DATE '2024-07-01'),
                (20, 140, 'EMEA', DATE '2024-05-01')
        """))
        await db.commit()
        dimension_id = str(dimension.id)

    original_target = 'prior_period(measure("target"), "month")' if authored else None
    create = {
        "name": "Prior target",
        "target_type": "prior_period",
        "target_period": "month",
        "target_expression": original_target,
        "time_dimension_id": dimension_id,
    }
    if guided:
        target = {"type": "prior_period", "period": "month"}
        if original_target:
            target["expression"] = original_target
        create["business_definition"] = {
            **target_case["patched"]["business_definition"], "target": target,
        }
    else:
        create["expression"] = 'measure("revenue")'
    created = await client.post(prefix, json=create)
    assert created.status_code == 201, created.text
    kpi_id = created.json()["id"]
    path = f"{prefix}/{kpi_id}"
    evaluate = f"{path}/evaluate?deployed_only=false"
    before = await client.post(evaluate)
    assert before.status_code == 200, before.text
    assert (before.json()["target"], before.json()["status"]) == ((80 if authored else 10), 1)

    if not authored:
        circular = {"target_period": "quarter", "target_expression": 'kpi("Prior target")'}
        refused_preview = await client.post(
            f"{prefix}/evaluate-adhoc", json={"edit": {"kpi_id": kpi_id, "changes": circular}},
        )
        refused_save = await client.patch(path, json=circular)
        assert refused_save.status_code == 400, refused_save.text
        assert refused_preview.status_code == 400, refused_preview.text
        assert refused_preview.json()["detail"] == refused_save.json()["detail"]
        assert refused_preview.json()["detail"]["cycles"] == ["Prior target -> Prior target"]

    changes = {"target_period": "quarter"}
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={"edit": {"kpi_id": kpi_id, "changes": changes}})
    assert preview.status_code == 200, preview.text
    if guided:
        changes = {**changes, "business_definition": created.json()["business_definition"]}
    saved = await client.patch(path, json=changes)
    assert saved.status_code == 200, saved.text
    expected_expression = 'prior_period(measure("target"), "quarter")' if authored else None
    assert saved.json()["target_expression"] == expected_expression
    if guided:
        assert saved.json()["business_definition"]["target"].get("expression") == expected_expression
    evaluated = await client.post(evaluate)
    assert evaluated.status_code == 200, evaluated.text
    for result in (preview.json(), evaluated.json()):
        assert (result["target"], result["status"]) == ((140, 0) if authored else (20, 1))

    reverted = await client.post(f"{path}/versions/1/revert")
    assert reverted.status_code == 200, reverted.text
    assert (reverted.json()["target_period"], reverted.json()["target_expression"]) == ("month", original_target)


@pytest.mark.asyncio
async def test_prior_period_target_save_requires_an_executable_formula(builder_model_on_fixed_day):
    """Prove target validation on create, partial update and restore (Bug-13723, Bug-17803, Bug-17886)."""
    client, prefix, _, region_id, factory = builder_model_on_fixed_day
    async with factory() as db:
        region = await db.get(Dimension, UUID(region_id))
        model = await db.get(Model, region.model_id)
        await acquire_model_definition_lock(db, model.id)
        dimension = Dimension(model_id=model.id, name="order_day", is_time_dim=True)
        db.add(dimension)
        await db.execute(text(f"""ALTER TABLE "{model.slug}"
            ADD COLUMN order_day date DEFAULT DATE '2024-08-01'"""))
        await db.execute(text(f"""UPDATE "{model.slug}" SET order_day = DATE '2023-08-01'
            WHERE region = 'APAC'"""))
        await db.commit()
        model_id, date_id = model.id, str(dimension.id)

    value = 'period_to_date(measure("revenue"), "year")'
    supported = f'prior_period({value}, "year")'
    scalar_target = f"coalesce({supported}, 0)"
    unsupported = f'prior_period({value} + literal(1), "year")'
    budget = 'measure("target")'
    daily_first = {"at_grain": "day", "non_additive_agg": "first"}
    definition = {
        "name": "Revenue versus prior year", "expression": value, "time_dimension_id": date_id,
        "target_type": "prior_period", "target_period": "year", "calc_agg_mode": "automatic",
    }

    def assert_refused(response, *, reduction=False):
        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        assert "Use a single period calculation inside prior_period()" in detail
        if reduction:
            assert "selected aggregation settings" in detail and "remove the surrounding expression" in detail

    assert_refused(await client.post(prefix, json={**definition, "target_expression": unsupported}))
    assert_refused(await client.post(prefix, json={
        **definition, **daily_first, "target_expression": scalar_target,
    }), reduction=True)
    async with factory() as db:
        assert await db.scalar(select(KPI.id).where(KPI.model_id == model_id)) is None
        assert await db.scalar(select(KPIVersion.id).limit(1)) is None

    created = await client.post(prefix, json={**definition, "target_expression": scalar_target})
    assert created.status_code == 201, created.text
    kpi_id = UUID(created.json()["id"])
    path = f"{prefix}/{kpi_id}"

    async def assert_evaluated(expected_target):
        response = await client.post(f"{path}/evaluate?deployed_only=false")
        assert response.status_code == 200, response.text
        result = response.json()
        assert not result["evaluation_failed"]
        assert (result["value"], result["target"]) == (50, expected_target)

    async def assert_saved(expected_target, version_numbers, **reduction):
        async with factory() as db:
            saved = await db.get(KPI, kpi_id)
            assert (saved.target_type, saved.target_expression) == ("prior_period", expected_target)
            assert (saved.at_grain, saved.non_additive_agg) == (
                reduction.get("at_grain"), reduction.get("non_additive_agg"),
            )
            assert saved.carry_forward is False
            assert (saved.inner_agg, saved.inner_grain, saved.outer_agg) == (None, None, None)
            history = select(KPIVersion.version_number).where(KPIVersion.kpi_id == kpi_id)
            assert list(await db.scalars(history.order_by(KPIVersion.version_number))) == version_numbers

    await assert_evaluated(40)
    for reduction in (
        daily_first,
        {"at_grain": "day"},
        {"non_additive_agg": "first"},
        {"carry_forward": True},
        {"inner_agg": "sum", "inner_grain": "day", "outer_agg": "avg"},
    ):
        assert_refused(await client.patch(path, json=reduction), reduction=True)
    await assert_saved(scalar_target, [1])

    patched = await client.patch(path, json={**daily_first, "target_expression": supported})
    assert patched.status_code == 200, patched.text
    await assert_evaluated(40)
    assert_refused(await client.patch(path, json={"target_expression": scalar_target}), reduction=True)
    await assert_saved(supported, [1, 2], **daily_first)
    preview = await client.post(f"{prefix}/evaluate-adhoc", json={
        "edit": {"kpi_id": str(kpi_id), "changes": {"target_expression": scalar_target}},
    })
    assert preview.status_code == 200, preview.text
    assert preview.json()["evaluation_failed"] and preview.json()["target"] is None

    patched = await client.patch(path, json={
        "target_expression": budget, "at_grain": None, "non_additive_agg": None,
    })
    assert patched.status_code == 200, patched.text
    assert patched.json()["target_expression"] == budget
    wrapped = f"coalesce({unsupported}, 0)"
    reversed_periods = f'period_to_date({supported}, "year")'
    for invalid in (unsupported, wrapped, reversed_periods):
        assert_refused(await client.patch(path, json={"target_expression": invalid}))
        preview = await client.post(f"{prefix}/evaluate-adhoc", json={
            "edit": {"kpi_id": str(kpi_id), "changes": {"target_expression": invalid}},
        })
        if invalid == wrapped:
            assert preview.status_code == 200, preview.text
            assert preview.json()["evaluation_failed"] and preview.json()["target"] is None
        else:
            assert_refused(preview)

    # A stored version may predate validation at the save boundary.
    async with factory() as db:
        versions = (await db.scalars(select(KPIVersion).where(KPIVersion.kpi_id == kpi_id)
                                     .order_by(KPIVersion.version_number))).all()
        assert [version.snapshot["target_expression"] for version in versions] == [scalar_target, supported, budget]
        versions[0].snapshot = {**versions[0].snapshot, **daily_first}
        versions[1].snapshot = {**versions[1].snapshot, "target_expression": unsupported}
        await db.commit()

    assert_refused(await client.post(f"{path}/versions/1/revert"), reduction=True)
    assert_refused(await client.post(f"{path}/versions/2/revert"))
    await assert_saved(budget, [1, 2, 3])
    await assert_evaluated(100)


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "entity", "label"), [
    ("parent_kpi_id", KPI, "parent KPI"),
    ("target_measure_id", Measure, "target measure"),
    ("time_dimension_id", Dimension, "calculation date dimension"),
])
async def test_kpi_revert_refuses_a_deleted_historical_reference(builder_model, field, entity, label):
    client, prefix, target_case, region_id, factory = builder_model
    create = {"name": "Historical reference", "expression": "literal(10)"}
    if field == "parent_kpi_id":
        parent = await client.post(prefix, json={"name": "Historical parent", "kpi_type": "composite"})
        assert parent.status_code == 201, parent.text
        reference_id = parent.json()["id"]
    elif field == "target_measure_id":
        reference_id = target_case["measures"][1]["id"]
        create["target_type"] = "measure"
    else:
        async with factory() as db:
            region = await db.get(Dimension, UUID(region_id))
            date = Dimension(model_id=region.model_id, name="order_day", is_time_dim=True)
            db.add(date)
            await db.commit()
            reference_id = str(date.id)

    created = await client.post(prefix, json={**create, field: reference_id})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    updated = await client.patch(path, json={field: None, "expression": "literal(20)"})
    assert updated.status_code == 200, updated.text
    async with factory() as db:
        await db.delete(await db.get(entity, UUID(reference_id)))
        await db.commit()

    history = await client.get(f"{path}/versions")
    assert history.status_code == 200, history.text
    assert history.json()[-1]["snapshot"][field] == reference_id
    for suffix in ("?validate_only=true", ""):
        refused = await client.post(f"{path}/versions/1/revert{suffix}")
        assert refused.status_code == 409, refused.text
        assert label in refused.json()["detail"]
        current = await client.get(path)
        assert current.status_code == 200, current.text
        assert (current.json()[field], current.json()["expression"]) == (None, "literal(20)")
        assert (await client.get(f"{path}/versions")).json() == history.json()


@pytest.mark.asyncio
async def test_kpi_revert_refuses_overlapping_historical_bands(builder_model):
    client, prefix, _, _, factory = builder_model
    valid_bands = [
        {"label": "Critical", "status": -1, "color": "#ff0000", "min": None, "max": 1},
        {"label": "Good", "status": 1, "color": "#008000", "min": 1, "max": None},
    ]
    created = await client.post(prefix, json={
        "name": "Historical bands", "expression": "literal(120)",
        "target_type": "static", "target_value": 100,
        "presentation_meta": {"evaluation_type": "percentage_of_target", "bands": valid_bands},
    })
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    updated = await client.patch(path, json={"expression": "literal(110)"})
    assert updated.status_code == 200, updated.text

    async def set_historical_bands(bands):
        async with factory() as db:
            version = await db.scalar(select(KPIVersion).where(
                KPIVersion.kpi_id == UUID(created.json()["id"]), KPIVersion.version_number == 1,
            ))
            snapshot = dict(version.snapshot)
            snapshot["presentation_meta"] = {**snapshot["presentation_meta"], "bands": bands}
            version.snapshot = snapshot
            await db.commit()
            return snapshot

    await set_historical_bands([
        {"label": "Critical", "color": "#ff0000", "min": None, "max": None},
        {"label": "Warning", "color": "#ffaa00", "min": None, "max": 1},
        {"label": "Good", "color": "#008000", "min": 1, "max": None},
    ])
    current = (await client.get(path)).json()
    history = (await client.get(f"{path}/versions")).json()
    for suffix in ("?validate_only=true", ""):
        refused = await client.post(f"{path}/versions/1/revert{suffix}")
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"]["message"] == "Invalid threshold band configuration"
        assert (await client.get(path)).json() == current
        assert (await client.get(f"{path}/versions")).json() == history

    recorded = await set_historical_bands([
        {k: v for k, v in band.items() if k != "status"} for band in valid_bands
    ])
    restored = await client.post(f"{path}/versions/1/revert")
    assert restored.status_code == 200, restored.text
    assert restored.json()["expression"] == "literal(120)"
    async with factory() as db:
        row = await db.get(KPI, UUID(created.json()["id"]))
        assert row.presentation_meta == recorded["presentation_meta"]
        versions = (await db.scalars(select(KPIVersion).where(
            KPIVersion.kpi_id == row.id,
        ).order_by(KPIVersion.version_number))).all()
        original, _, latest = versions
        assert original.snapshot == recorded
        assert latest.snapshot["presentation_meta"] == row.presentation_meta

    loaded = await client.get(path)
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["presentation_meta"] == recorded["presentation_meta"]
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    result = evaluated.json()
    assert (result["value"], result["target"], result["status"], result["status_label"]) == (120, 100, None, "Good")


@pytest.mark.asyncio
async def test_unpublished_dependency_is_protected_until_model_redeployment(builder_with_binding):
    client, prefix, _, region_id, factory = builder_with_binding

    async def deploy_current_model(number):
        async with factory() as db:
            model_id = (await db.get(Dimension, UUID(region_id))).model_id
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            version = ModelVersion(
                model_id=model_id, version_number=number, created_by="test",
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add(version)
            await db.flush()
            model.deployed_version_id = version.id
            model.deploy_epoch += 1
            await db.commit()

    base = await client.post(prefix, json={"name": "Base KPI", "expression": "literal(10)"})
    assert base.status_code == 201, base.text
    dependent = await client.post(prefix, json={"name": "Dependent KPI", "expression": 'kpi("Base KPI")'})
    assert dependent.status_code == 201, dependent.text
    base_path = f'{prefix}/{base.json()["id"]}'
    path = f'{prefix}/{dependent.json()["id"]}'

    async def assert_served_value(expected):
        evaluated = await client.post(f"{path}/evaluate")
        assert evaluated.status_code == 200, evaluated.text
        assert evaluated.json()["value"] == expected

    await deploy_current_model(1)
    for item in (base_path, path):
        published = await client.post(f"{item}/deploy")
        assert published.status_code == 200, published.text
    await assert_served_value(10)

    unpublished = await client.post(f"{path}/undeploy")
    assert unpublished.status_code == 200, unpublished.text
    edited = await client.patch(path, json={"expression": "literal(11)"})
    assert edited.status_code == 200, edited.text
    refused = await client.delete(base_path)
    assert refused.status_code == 409, refused.text
    assert "Dependent KPI" in refused.json()["detail"]
    assert (await client.get(base_path)).json()["is_deployed"] is True
    assert (await client.get(path)).json()["is_deployed"] is False

    republished = await client.post(f"{path}/deploy")
    assert republished.status_code == 200, republished.text
    await assert_served_value(10)
    await deploy_current_model(2)
    deleted = await client.delete(base_path)
    assert deleted.status_code == 204, deleted.text
    await assert_served_value(11)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["expression", "target_expression", "guided", "overridden"])
async def test_kpi_revert_refuses_a_formula_naming_a_deleted_kpi(builder_model, field):
    """A restored formula or target cannot name a KPI deleted since it was saved (Bug-16628)."""
    client, prefix, _, _, _ = builder_model
    dependency = await client.post(prefix, json={"name": "Deleted dependency", "expression": "literal(5)"})
    assert dependency.status_code == 201, dependency.text
    reference = 'kpi("Deleted dependency")'
    if field == "expression":
        create, replacement = {"expression": reference}, {"expression": "literal(20)"}
    elif field == "target_expression":
        create = {"expression": "literal(10)", "target_type": "expression", "target_expression": reference}
        replacement = {"target_type": "static", "target_value": 100}
    else:
        create = {"business_definition": {
            "builder": "business_kpi", "version": 1,
            "formula": {"type": "composite_score", "components": [{"kpi_name": "Deleted dependency", "weight": 1.0}]},
        }}
        if field == "overridden":
            create["expression"] = "literal(12)"
        replacement = {"business_definition": None, "expression": "literal(11)"}
    created = await client.post(prefix, json={"name": "Formula consumer", **create})
    assert created.status_code == 201, created.text
    path = f'{prefix}/{created.json()["id"]}'
    updated = await client.patch(path, json=replacement)
    assert updated.status_code == 200, updated.text
    if field in ("guided", "overridden"):
        restored = await client.post(f"{path}/versions/1/revert")
        assert restored.status_code == 200, restored.text
        assert restored.json()["expression"] == created.json()["expression"]
        assert restored.json()["business_definition"]["formula"] == create["business_definition"]["formula"]
        updated = await client.patch(path, json=replacement)
        assert updated.status_code == 200, updated.text
    deleted = await client.delete(f'{prefix}/{dependency.json()["id"]}')
    assert deleted.status_code == 204, deleted.text

    history = await client.get(f"{path}/versions")
    assert history.status_code == 200, history.text
    if field == "overridden":
        for invalid in (
            await client.post(prefix, json={"name": "Another consumer", **create}),
            await client.patch(path, json=create),
        ):
            assert invalid.status_code == 400, invalid.text
            assert invalid.json()["detail"]["errors"][0]["code"] == "UNKNOWN_KPI"
    for suffix in ("?validate_only=true", ""):
        refused = await client.post(f"{path}/versions/1/revert{suffix}")
        assert refused.status_code == 400, refused.text
        assert [error["code"] for error in refused.json()["detail"]["errors"]] == ["UNKNOWN_KPI"]
        current = await client.get(path)
        assert current.status_code == 200, current.text
        assert {key: current.json()[key] for key in replacement} == {
            key: updated.json()[key] for key in replacement
        }
        assert (await client.get(f"{path}/versions")).json() == history.json()


@pytest.mark.asyncio
async def test_overridden_guided_score_keeps_its_dependency_until_detached(builder_model):
    client, prefix, _, _, _ = builder_model
    base = await client.post(prefix, json={"name": "Base KPI", "expression": "literal(10)"})
    assert base.status_code == 201, base.text
    base_path = f'{prefix}/{base.json()["id"]}'
    score = await client.post(prefix, json={
        "name": "Adjusted Score", "expression": "literal(11)",
        "business_definition": {
            "builder": "business_kpi", "version": 1,
            "formula": {"type": "composite_score", "components": [{"kpi_name": "Base KPI", "weight": 1.0}]},
        },
    })
    assert score.status_code == 201, score.text
    path = f'{prefix}/{score.json()["id"]}'
    saved = (await client.get(path)).json()
    definition = saved["business_definition"]
    assert definition["formula"]["components"][0]["kpi_name"] == "Base KPI"
    assert saved["expression"] == "literal(11)"
    assert not saved["target_expression"]

    refused = await client.delete(base_path)
    assert refused.status_code == 409, refused.text
    assert "Adjusted Score" in refused.json()["detail"]
    assert (await client.get(base_path)).json()["expression"] == "literal(10)"
    assert (await client.get(path)).json() == saved

    restored = await client.patch(path, json={"expression": None})
    assert restored.status_code == 200, restored.text
    assert restored.json()["expression"] == definition["_compiled"]["expression"]
    evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
    assert evaluated.status_code == 200, evaluated.text
    assert evaluated.json()["value"] == 10

    detached = await client.patch(path, json={"business_definition": None, "expression": "literal(11)"})
    assert detached.status_code == 200, detached.text
    deleted = await client.delete(base_path)
    assert deleted.status_code == 204, deleted.text


@pytest.mark.asyncio
async def test_kpi_revert_rejects_dependency_cycles_across_value_target_composite_and_rename(builder_model):
    client, prefix, _, _, _ = builder_model

    # Value-expression cycle introduced by a later edit on another KPI.
    peer = await client.post(prefix, json={"name": "Cycle Peer", "expression": "literal(10)"})
    assert peer.status_code == 201, peer.text
    peer_path = f'{prefix}/{peer.json()["id"]}'

    primary = await client.post(prefix, json={"name": "Cycle Primary", "expression": 'kpi("Cycle Peer")'})
    assert primary.status_code == 201, primary.text
    primary_path = f'{prefix}/{primary.json()["id"]}'

    updated = await client.patch(primary_path, json={"expression": "literal(20)"})
    assert updated.status_code == 200, updated.text
    peer_ref = await client.patch(peer_path, json={"expression": 'kpi("Cycle Primary")'})
    assert peer_ref.status_code == 200, peer_ref.text

    for suffix in ("?validate_only=true", ""):
        refused = await client.post(f"{primary_path}/versions/1/revert{suffix}")
        assert refused.status_code == 400, refused.text
        detail = refused.json()["detail"]
        assert detail["message"] == "KPI definition would create a dependency cycle"
        assert detail["cycles"]

    still_current = await client.get(primary_path)
    assert still_current.status_code == 200, still_current.text
    assert still_current.json()["expression"] == "literal(20)"
    versions = await client.get(f"{primary_path}/versions")
    assert [v["version_number"] for v in versions.json()] == [2, 1]

    # Target-expression cycle on revert.
    target_src = await client.post(prefix, json={"name": "Target Cycle Source", "expression": "literal(50)"})
    assert target_src.status_code == 201, target_src.text
    target_holder = await client.post(prefix, json={
        "name": "Target Cycle Holder",
        "expression": "literal(10)",
        "target_type": "expression",
        "target_expression": 'kpi("Target Cycle Source")',
    })
    assert target_holder.status_code == 201, target_holder.text
    holder_path = f'{prefix}/{target_holder.json()["id"]}'

    assert (await client.patch(holder_path, json={"target_type": "static", "target_value": 100})).status_code == 200
    assert (await client.patch(
        f'{prefix}/{target_src.json()["id"]}',
        json={"expression": 'kpi("Target Cycle Holder")'},
    )).status_code == 200

    target_refused = await client.post(f"{holder_path}/versions/1/revert")
    assert target_refused.status_code == 400, target_refused.text
    assert target_refused.json()["detail"]["message"] == "KPI definition would create a dependency cycle"
    assert (await client.get(holder_path)).json()["target_type"] == "static"
    assert [v["version_number"] for v in (await client.get(f"{holder_path}/versions")).json()] == [2, 1]

    # Composite ownership plus expression cycle on revert, and valid revert that detaches ownership.
    parent = await client.post(prefix, json={
        "name": "Composite Owner",
        "kpi_type": "composite",
        "expression": "literal(0)",
    })
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    bridge = await client.post(prefix, json={"name": "Cycle Bridge", "expression": "literal(10)"})
    assert bridge.status_code == 201, bridge.text
    owned_child = await client.post(prefix, json={
        "name": "Owned Child",
        "expression": 'kpi("Cycle Bridge")',
        "parent_kpi_id": parent_id,
    })
    assert owned_child.status_code == 201, owned_child.text
    owned_path = f'{prefix}/{owned_child.json()["id"]}'

    assert (await client.patch(owned_path, json={"expression": "literal(5)", "parent_kpi_id": None})).status_code == 200
    assert (await client.patch(
        f'{prefix}/{bridge.json()["id"]}',
        json={"expression": 'kpi("Composite Owner")'},
    )).status_code == 200
    assert (await client.post(f"{owned_path}/versions/1/revert")).status_code == 400

    detach_child = await client.post(prefix, json={
        "name": "Detach Child",
        "expression": 'kpi("Composite Owner")',
    })
    assert detach_child.status_code == 201, detach_child.text
    detach_path = f'{prefix}/{detach_child.json()["id"]}'
    assert (await client.patch(detach_path, json={"expression": "literal(5)", "parent_kpi_id": parent_id})).status_code == 200
    detached = await client.post(f"{detach_path}/versions/1/revert")
    assert detached.status_code == 200, detached.text
    assert detached.json()["parent_kpi_id"] is None

    # A rename rewrites the references to the renamed KPI, so a rename that
    # points the KPI at one of those referrers closes a cycle.
    alpha = await client.post(prefix, json={"name": "Alpha Name", "expression": "literal(10)"})
    assert alpha.status_code == 201, alpha.text
    alpha_path = f'{prefix}/{alpha.json()["id"]}'
    beta = await client.post(prefix, json={"name": "Beta Name", "expression": 'kpi("Alpha Name")'})
    assert beta.status_code == 201, beta.text
    beta_path = f'{prefix}/{beta.json()["id"]}'
    refused = await client.patch(alpha_path, json={"name": "Alpha Renamed", "expression": 'kpi("Beta Name")'})
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"]["cycles"]
    unchanged = (await client.get(alpha_path)).json()
    assert (unchanged["name"], unchanged["expression"]) == ("Alpha Name", "literal(10)")
    assert (await client.get(beta_path)).json()["expression"] == 'kpi("Alpha Name")'
    guided = {
        "builder": "business_kpi", "version": 1,
        "formula": {"type": "composite_score", "components": [{"kpi_name": "Alpha Name", "weight": 1.0}]},
        "target": {"type": "expression", "expression": 'kpi("Alpha Name")'},
    }
    score = await client.post(prefix, json={"name": "Guided Score", "business_definition": guided})
    assert score.status_code == 201, score.text
    score_path = f'{prefix}/{score.json()["id"]}'
    override = await client.post(prefix, json={
        "name": "Adjusted Score", "business_definition": guided,
        "expression": 'kpi("Alpha Name") + literal(1)',
    })
    assert override.status_code == 201, override.text
    override_path = f'{prefix}/{override.json()["id"]}'
    certified = await client.post(f"{score_path}/certify", json={})
    assert certified.status_code == 200, certified.text
    versions = (await client.get(f"{score_path}/versions")).json()

    assert (await client.patch(alpha_path, json={"name": "Alpha Renamed"})).status_code == 200
    assert (await client.get(beta_path)).json()["expression"] == 'kpi("Alpha Renamed")'
    assert (await client.patch(alpha_path, json={"expression": 'kpi("Beta Name")'})).status_code == 400

    async def check_score(path, name):
        saved = (await client.get(path)).json()
        definition = saved["business_definition"]
        assert definition["formula"]["components"][0]["kpi_name"] == name
        assert saved["target_expression"] == definition["target"]["expression"] == f'kpi("{name}")'
        compiled = definition["_compiled"]
        assert saved["expression"] == compiled["expression"] == compiled["base_expression"]
        evaluated = await client.post(f"{path}/evaluate?deployed_only=false")
        assert evaluated.status_code == 200, evaluated.text
        assert (evaluated.json()["value"], evaluated.json()["target"]) == (10, 10)
        return saved

    renamed = await check_score(score_path, "Alpha Renamed")
    assert renamed["certification_status"] == "certified"
    assert (await client.get(f"{score_path}/versions")).json() == versions
    fields = ("expression", "target_type", "target_expression", "business_definition")
    copied = await client.post(prefix, json={
        "name": "Guided Score Copy", **{key: renamed[key] for key in fields},
    })
    assert copied.status_code == 201, copied.text
    copy_path = f'{prefix}/{copied.json()["id"]}'
    await check_score(copy_path, "Alpha Renamed")

    for path, expected in ((score_path, None), (override_path, 'kpi("Alpha Renamed") + literal(1)')):
        edit = await client.patch(path, params={"capture_history": True}, json={"expression": "literal(5)"})
        assert edit.status_code == 200, edit.text
        assert edit.json()["canvas_history"]["before"]["expression"] == expected

    restored = await client.post(f"{alpha_path}/versions/1/revert")
    assert restored.status_code == 200, restored.text
    await check_score(copy_path, "Alpha Name")

    # A historical parent is still valid by ID but restoring the edge closes a cycle.
    first = await client.post(prefix, json={"name": "First Composite", "kpi_type": "composite", "expression": "literal(1)"})
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    second = await client.post(prefix, json={
        "name": "Second Composite", "kpi_type": "composite", "expression": "literal(2)", "parent_kpi_id": first_id,
    })
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]
    second_path = f"{prefix}/{second_id}"
    current = await client.patch(second_path, json={"parent_kpi_id": None, "expression": "literal(3)"})
    assert current.status_code == 200, current.text
    reversed_parent = await client.patch(f"{prefix}/{first_id}", json={"parent_kpi_id": second_id})
    assert reversed_parent.status_code == 200, reversed_parent.text
    history = await client.get(f"{second_path}/versions")
    assert history.status_code == 200, history.text

    for suffix in ("?validate_only=true", ""):
        refused = await client.post(f"{second_path}/versions/1/revert{suffix}")
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"]["cycles"]
        kpi = (await client.get(second_path)).json()
        assert (kpi["parent_kpi_id"], kpi["expression"]) == (None, "literal(3)")
        assert (await client.get(f"{second_path}/versions")).json() == history.json()

    assert (await client.patch(f"{prefix}/{first_id}", json={"parent_kpi_id": None})).status_code == 200
    restored = await client.post(f"{second_path}/versions/1/revert")
    assert restored.status_code == 200, restored.text
    assert (restored.json()["parent_kpi_id"], restored.json()["expression"]) == (first_id, "literal(2)")
