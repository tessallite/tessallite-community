"""Bug-12519: addition-only checks of the Technical persona model query."""
from datetime import datetime, timezone
import json
import os
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from shared.data_quality import model_query, validator
from shared.data_quality.model_query import ModelQueryTarget
from shared.db.models import (
    DataQualityRule, DataQualityViolation, DataSource, Dimension, Measure,
    Model, ModelAlert, ModelColumn, ModelTable, ModelVersion, Project, ProjectConnection,
)
from shared.model_snapshot.serialiser import snapshot_model
from shared.model_snapshot.preflight import validate_snapshot_values
from src.api import data_quality
from src.api.personas import seed_technical_persona
from src.auth.middleware import CurrentUser
from shared.schemas.pydantic_models import DataQualityRuleCreate, DataQualityRuleUpdate
from shared.tests.real_pg import registered_tenant_authority
from tests.integration.test_phase1_declarations_db import _migrated_db  # noqa: F401
from tests.integration.test_publication_impact_witness_db import _workload_router  # noqa: F401

pytestmark = pytest.mark.integration


async def _seed(factory, target_type, rule_type="not_null", config=None):
    async with factory() as db:
        project = Project(id=uuid4(), slug="dq", display_name="DQ")
        db.add(project)
        await db.flush()
        model = Model(id=uuid4(), project_id=project.id, slug="dq", display_name="DQ", seed="dq")
        connection = ProjectConnection(id=uuid4(), project_id=project.id,
                                       display_name="Source", connection_type="postgresql", encrypted_credentials=b"", config={})
        db.add_all([model, connection])
        await db.flush()
        source = DataSource(id=uuid4(), model_id=model.id, project_connection_id=connection.id,
                            source_type="postgresql", display_name="Source", config={})
        db.add(source)
        await db.flush()
        table = ModelTable(id=uuid4(), model_id=model.id, source_id=source.id,
                           table_type="fact", physical_name="public.orders", alias="orders", display_name="Orders")
        db.add(table)
        await db.flush()
        column = ModelColumn(id=uuid4(), model_table_id=table.id, column_name="qty", data_type="integer")
        db.add(column)
        await db.flush()
        target = column
        if target_type == "column":
            db.add(Dimension(model_id=model.id, name="quantity", source_column_id=column.id))
            await db.flush()
        if target_type != "column":
            owner = Dimension if target_type == "dimension" else Measure
            target = owner(id=uuid4(), model_id=model.id, name="quantity", source_column_id=column.id)
            db.add(target)
            await db.flush()
        previous = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rule = DataQualityRule(id=uuid4(), model_id=model.id, target_type=target_type,
                               target_id=target.id, name="Required quantity", rule_type=rule_type,
                               rule_config=config or {}, is_enabled=True, severity="error",
                               last_checked_at=previous, last_violation_count=7)
        db.add(rule)
        await db.flush()
        db.add(DataQualityViolation(rule_id=rule.id, violation_count=7, detected_at=previous))
        await db.commit()
        return project.id, model.id, source.id, rule.id, previous


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "http_status", "error_type", "enabled", "expected_reason", "technical_access"), [
    pytest.param(0, 200, None, True, None, "enabled", id="pass"),
    pytest.param(1, 200, None, True, None, "enabled", id="violation"),
    pytest.param(None, None, None, True, "The query service could not be reached.", "enabled", id="connection-failed"),
    pytest.param(None, None, None, False, "The query service could not be reached.", "enabled", id="disabled"),
    pytest.param(None, 409, "deployment_changed", True,
                 "The model deployment changed during the check. Wait for deployment to finish before adding the rule again.", "enabled", id="deployment-changed"),
    pytest.param(None, 422, None, True,
                 "The query service rejected the check query. Review the rule against the deployed model.", "enabled", id="query-rejected"),
    pytest.param(None, 503, None, True,
                 "The query service could not run the check. Verify that the service and model deployment are available.", "enabled", id="query-service-unavailable"),
    pytest.param(None, 418, "unrecognized", True,
                 "The Technical persona model query could not be evaluated.", "enabled", id="unknown-response"),
    pytest.param(None, None, None, True, "The model's Technical persona is unavailable.",
                 "missing", id="no-technical-persona"),
    pytest.param(None, None, None, True, "The model's Technical persona is unavailable.",
                 "disabled", id="technical-access-disabled"),
])
async def test_addition_checks_only_new_rule_and_records_model_health(
    _migrated_db, monkeypatch, caplog, count, http_status, error_type, enabled, expected_reason, technical_access,
):
    """Bug-14524: an incomplete check retains its safe reason in authoring and Model Health."""
    factory, _schema = _migrated_db
    project, model, _source, old_rule, previous = await _seed(factory, "column")
    async with factory() as db:
        base = Measure(id=uuid4(), model_id=model, name="Quantity",
                       source_column_id=(await db.get(DataQualityRule, old_rule)).target_id,
                       data_type="integer", default_agg="sum")
        target = Measure(id=uuid4(), model_id=model, name="Published profit", measure_type="calculated",
                         expression='measure("Quantity") + 1', calc_agg_mode="per_row_then_aggregate",
                         is_additive=False, data_type="numeric")
        db.add_all([base, target])
        technical = None
        if technical_access != "missing":
            technical = await seed_technical_persona(db, model)
            if technical_access == "disabled":
                technical.includes_hidden_columns = False
        await db.flush()
        snapshot = await snapshot_model(model, db)
        version = ModelVersion(model_id=model, version_number=1, snapshot_json=snapshot, created_by="dq-test")
        db.add(version); await db.flush()
        deployed = await db.get(Model, model)
        deployed.deployed_version_id, deployed.deploy_epoch = version.id, 1
        target_id, version_id = target.id, version.id
        technical_id = technical.id if technical is not None else None
        target.name = "Draft profit"
        await db.commit()

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db
    monkeypatch.setattr(data_quality, "get_tenant_db", tenant_db)

    private_detail = "Private query service details"

    def query_response(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["model_id"] == str(model)
        assert payload["persona_id"] == str(technical_id)
        assert payload["expected_deployments"][str(model)]["deployed_version_id"] == str(version_id)
        assert "Published profit" in payload["raw_query"] and "Draft profit" not in payload["raw_query"]
        if http_status is None:
            raise httpx.ConnectError(private_detail)
        if http_status == 200:
            return httpx.Response(http_status, json={"rows": [{"n": count}]})
        if http_status == 503:
            return httpx.Response(http_status, text=private_detail)
        detail = private_detail if error_type is None else {"error_type": error_type, "message": private_detail}
        return httpx.Response(http_status, json={"detail": detail})

    execute = Mock(side_effect=query_response)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(model_query.httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(execute), **kwargs,
    ))
    monkeypatch.setattr(data_quality, "visible_stored_sample_targets", AsyncMock(return_value=set()))
    user = CurrentUser(user_id="dq", tenant_id="dq", email="dq@example.test", role="tenant_admin")
    created = await data_quality.create_rule(project, model, DataQualityRuleCreate(
        name="Profit check", target_type="measure", target_id=target_id,
        rule_type="range", rule_config={"min": 0}, severity="info", is_enabled=enabled), user)
    expected_checks = int(technical_access == "enabled")
    assert execute.call_count == expected_checks
    assert created.last_checked_at is not None
    assert created.last_violation_count == count
    assert created.last_check_error == expected_reason
    assert private_detail not in caplog.text
    if http_status is not None and expected_reason:
        assert f"HTTPStatusError {http_status}" in caplog.text
    listed = {rule.id: rule for rule in await data_quality.list_rules(project, model, user)}
    assert listed[created.id].last_violation_count is None
    assert listed[created.id].last_check_error == expected_reason
    async with factory() as db:
        saved = await db.get(DataQualityRule, created.id)
        assert saved.last_violation_count == count
        old = await db.get(DataQualityRule, old_rule)
        assert old.last_checked_at == previous and old.last_violation_count == 7
        validate_snapshot_values(await snapshot_model(model, db))
        violations = list((await db.execute(select(DataQualityViolation.violation_count).where(
            DataQualityViolation.rule_id == created.id))).scalars())
        assert violations == ([1] if count == 1 else [])
        alerts = list((await db.execute(select(ModelAlert).where(
            ModelAlert.related_object_id == created.id))).scalars())
        assert len(alerts) == (0 if count == 0 else 1)
        if alerts:
            assert alerts[0].category == "data_quality"
            assert alerts[0].related_object_type == "data_quality_rule"
            assert alerts[0].severity == ("error" if expected_reason else "info")
            assert (alerts[0].resolved_at is None) == enabled
            if expected_reason:
                assert alerts[0].detail == expected_reason
    renamed = await data_quality.update_rule(
        project, model, created.id, DataQualityRuleUpdate(name="Renamed check", is_enabled=True), user,
    )
    assert renamed.last_check_error == expected_reason
    assert execute.call_count == expected_checks  # Metadata edits never rescan this or older rules.
    edited = await data_quality.update_rule(project, model, created.id, DataQualityRuleUpdate(rule_config={"min": 2}), user)
    assert edited.last_checked_at is None and edited.last_violation_count is None
    assert edited.last_check_error is None
    assert execute.call_count == expected_checks
    async with factory() as db:
        alert = (await db.execute(select(ModelAlert).where(
            ModelAlert.related_object_id == created.id, ModelAlert.resolved_at.is_(None)))).scalar_one()
        assert alert.severity == "warning" and "has not been checked" in alert.title
    await data_quality.delete_rule(project, model, created.id, user)
    async with factory() as db:
        assert (await db.execute(select(func.count()).select_from(ModelAlert).where(
            ModelAlert.related_object_id == created.id, ModelAlert.resolved_at.is_(None)))).scalar_one() == 0


@pytest.mark.asyncio
async def test_invalid_rule_save_preserves_definition_and_previous_results(_migrated_db, monkeypatch):
    """Invalid authoring cannot mutate a rule or invoke a model check."""
    factory, _schema = _migrated_db
    project, model, _source, rule_id, previous = await _seed(factory, "column", "range", {"min": 1})
    async def tenant_db(_tenant):
        async with factory() as db:
            yield db
    monkeypatch.setattr(data_quality, "get_tenant_db", tenant_db)
    check = AsyncMock()
    monkeypatch.setattr(data_quality, "check_new_rule", check)
    user = CurrentUser(user_id="dq", tenant_id="dq", email="dq@example.test", role="tenant_admin")
    async with factory() as db:
        target_id = (await db.get(DataQualityRule, rule_id)).target_id
    with pytest.raises(HTTPException) as invalid:
        await data_quality.create_rule(project, model, DataQualityRuleCreate(
            name="Invalid", target_type="column", target_id=target_id, rule_type="range", rule_config={}), user)
    assert invalid.value.status_code == 422
    with pytest.raises(HTTPException) as changed:
        await data_quality.update_rule(project, model, rule_id,
            DataQualityRuleUpdate(name="Must not persist", rule_config={}), user)
    assert changed.value.status_code == 422
    check.assert_not_awaited()
    async with factory() as db:
        saved = await db.get(DataQualityRule, rule_id)
        assert saved.name == "Required quantity" and saved.rule_config == {"min": 1}
        assert saved.last_checked_at == previous and saved.last_violation_count == 7
        assert (await db.execute(select(func.count()).select_from(DataQualityRule))).scalar_one() == 1


@pytest.mark.asyncio
async def test_exact_bigint_range_bound_matches_native_model_value_count(_migrated_db, monkeypatch):
    """Bug-12950: a model result retains its exact numeric range threshold."""
    factory, _schema = _migrated_db
    rule = DataQualityRule(model_id=uuid4(), rule_type="range", rule_config={"min": 9007199254740993})
    target = ModelQueryTarget("(SELECT 9007199254740992::bigint AS dq_value) AS model_result", {}, "technical", "bigint",
                              '"model_result"', '"dq_value"')
    async def native_transport(_model, sql, _bearer, _target):
        async with factory() as db:
            return [dict(row) for row in (await db.execute(text(sql))).mappings()]
    monkeypatch.setattr(validator, "execute_model_check", native_transport)
    actual, _ = await validator._count_violations(rule, "fixture", target)
    async with factory() as db:
        expected = (await db.execute(text("SELECT COUNT(*) FROM (VALUES (9007199254740992::bigint)) t(v) WHERE v < :minimum"),
                                     {"minimum": rule.rule_config["min"]})).scalar_one()
    assert actual == expected == 1


@pytest.mark.asyncio
async def test_column_rules_require_a_queryable_model_dimension(_migrated_db, _workload_router, monkeypatch):
    from shared.data_quality.model_query import load_query_target
    from shared.workload_binding import RecordedWorkload, WorkloadBindRequest, probe_recorded_workloads
    from shared.model_snapshot.rehydrator import SnapshotSchemaError
    from shared.db.models import LocalUser, FactGroup, FactGroupTableBinding

    factory, schema = _migrated_db
    account_id = uuid4()
    project_id, model_id, _source, old_rule, _previous = await _seed(factory, "column")
    async with factory() as db:
        rule = await db.get(DataQualityRule, old_rule)
        column_id = rule.target_id
        dimension = (await db.execute(select(Dimension).where(Dimension.model_id == model_id))).scalar_one()
        await seed_technical_persona(db, model_id)
        group = FactGroup(model_id=model_id, name="Rows", slug="rows")
        db.add(group)
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=group.id,
            model_table_id=(await db.get(ModelColumn, column_id)).model_table_id))
        db.add(LocalUser(id=account_id, username="test", email="test@example.test", hashed_password="unused",
                         role="tenant_admin", is_active=True, token_version=0))
        await db.flush()
        snapshot = await snapshot_model(model_id, db)
        snapshot["dimensions"] = []
        version = ModelVersion(model_id=model_id, version_number=1, snapshot_json=snapshot, created_by="test")
        db.add(version)
        await db.flush()
        model = await db.get(Model, model_id)
        model.deployed_version_id, model.deploy_epoch = version.id, 1
        dimension_id = dimension.id
        await db.commit()

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db
    monkeypatch.setattr(data_quality, "get_tenant_db", tenant_db)
    user = CurrentUser(user_id="test", tenant_id=schema.removesuffix("_meta"), email="test@example.test", role="tenant_admin")
    with pytest.raises(HTTPException) as refused:
        await data_quality.create_rule(project_id, model_id, DataQualityRuleCreate(
            name="Physical only", target_type="column", target_id=column_id, rule_type="not_null"), user)
    assert refused.value.status_code == 422
    with pytest.raises(SnapshotSchemaError, match="queryable dimension"):
        validate_snapshot_values(snapshot)
    async with factory() as db:
        assert (await db.execute(select(func.count()).select_from(DataQualityRule))).scalar_one() == 1
        with pytest.raises(ValueError, match="queryable dimension"):
            await load_query_target(await db.get(DataQualityRule, old_rule), db)
        model = await db.get(Model, model_id)
        version = await db.get(ModelVersion, model.deployed_version_id)
        snapshot["dimensions"] = [{"id": str(dimension_id), "model_id": str(model_id),
                                   "name": "quantity", "source_column_id": str(column_id)}]
        version.snapshot_json = snapshot
        await db.commit()
        target = await load_query_target(await db.get(DataQualityRule, old_rule), db)
        assert '"quantity"' in target.relation and '"qty"' not in target.relation

    # The actual query-router's binder is the authority for the semantic name.
    request = WorkloadBindRequest(model_id=model_id, version_id=version.id, deploy_epoch=1,
        snapshot=snapshot, queries=[RecordedWorkload(query=f'SELECT "{name}" FROM dq',
            principal={"user_identity": "test", "roles": [], "groups": [], "claims": {}},
            caller={"user_id": "test@example.test", "email": "test@example.test", "tenant_id": user.tenant_id,
                    "role": "tenant_admin", "roles": [], "persona_id": None, "kind": "user",
                    "account_id": str(account_id)})
            for name in ("qty", "quantity")])
    physical_only = request.model_copy(update={
        "snapshot": {**snapshot, "dimensions": []}, "queries": request.queries[:1],
    })
    semantic = request.model_copy(update={"queries": request.queries[1:]})
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ["TESSALLITE_IMPORTER_REHYDRATION_DB_URL"]
    async with registered_tenant_authority(url, monkeypatch, tenant_id=user.tenant_id):
        assert (await probe_recorded_workloads(user.tenant_id, physical_only)).verdicts == [False]
        assert (await probe_recorded_workloads(user.tenant_id, semantic)).verdicts == [True]


@pytest.mark.asyncio
async def test_custom_sql_counts_literal_placeholder_in_model_results(_migrated_db, monkeypatch):
    factory, _schema = _migrated_db
    rule = DataQualityRule(model_id=uuid4(), rule_type="custom_sql", rule_config={
        "sql": "SELECT COUNT(*) FROM {{model}} WHERE {{field}} = '{{field}}'",
    })
    target = ModelQueryTarget('"sales"', {}, "technical", "text", '"sales"', '"Status"')
    async with factory() as db:
        await db.execute(text('CREATE TEMP TABLE sales ("Status" text) ON COMMIT DROP'))
        await db.execute(text("INSERT INTO sales VALUES ('{{field}}'), ('ok')"))

        async def native_transport(_model, sql, _bearer, _target):
            return [dict(row) for row in (await db.execute(text(sql))).mappings()]

        monkeypatch.setattr(validator, "execute_model_check", native_transport)
        count, _ = await validator._count_violations(rule, "fixture", target)
        assert count == 1
        await db.execute(text("""DELETE FROM sales WHERE "Status" = '{{field}}'"""))
        count, _ = await validator._count_violations(rule, "fixture", target)
        assert count == 0
