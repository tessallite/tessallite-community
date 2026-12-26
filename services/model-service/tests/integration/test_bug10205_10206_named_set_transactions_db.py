"""Named-set usage and revert transaction boundaries on real PostgreSQL.

Bug-10205 (FMS-04): a usage report whose parent set vanishes after lookup is
acknowledged (not a 500), and a rotation failure never poisons the insert.
Bug-10206 (FMS-05): reverting to a historical name now held by another set is
a clean 409 with no partial change; a valid revert still appends history.

The endpoints run for real; only ``get_tenant_db`` is pointed at the isolated
schema. State is always checked from a fresh session.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from src.api import named_set_visibility

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

# Fresh router, XMLA and preparation processes can share compiled imports
# without sharing any model, session or permission state.
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("deploy_bytecode_cache")]

_REAL_PROBE_BINDS = named_set_visibility.probe_binds
_REAL_PROBE_BINDS_BATCH = named_set_visibility.probe_binds_batch

# A signed-in modeller: like a real CurrentUser, it carries no embed persona claim.
_USER = MagicMock(
    tenant_id="t", email="modeler@x.com", user_id="u1", raw_token="x", persona_id=None,
    account_id=uuid.uuid4(),
)


@contextmanager
def _endpoint_db(factory, on_get=None, on_execute=None):
    """Route the endpoint's tenant session to the isolated schema."""

    async def _tenant_db(_tenant_id):
        async with factory() as db:
            if on_get is not None:
                real_get = db.get

                async def _get(cls, ident, *a, **kw):
                    obj = await real_get(cls, ident, *a, **kw)
                    await on_get(cls, obj)
                    return obj

                db.get = _get
                real_scalar = db.scalar

                async def _scalar(stmt, *a, **kw):  # parent-scoped record lookups
                    obj = await real_scalar(stmt, *a, **kw)
                    if hasattr(type(obj), "__mapper__"):
                        await on_get(type(obj), obj)
                    return obj

                db.scalar = _scalar
            if on_execute is not None:
                real_execute = db.execute

                async def _execute(stmt, *a, **kw):
                    await on_execute(db, real_execute, stmt)
                    return await real_execute(stmt, *a, **kw)

                db.execute = _execute
            yield db

    with patch("src.api.named_sets.get_tenant_db", _tenant_db):
        yield


async def _seed_set(factory, name: str, *, versions: list[dict] | None = None):
    from shared.db.models import Model, NamedSet, NamedSetVersion

    async with factory() as s:
        model_id = await _seed_model(s)
        project_id = (await s.get(Model, model_id)).project_id
        ns = NamedSet(
            id=uuid.uuid4(), model_id=model_id, name=name, expression="",
            list_type="sql_fixed", certification_status="draft",
        )
        s.add(ns)
        await s.flush()
        for i, snap in enumerate(versions or [], start=1):
            s.add(NamedSetVersion(
                named_set_id=ns.id, version_number=i, snapshot=snap,
                change_summary="seed",
            ))
        await s.commit()
        return project_id, model_id, ns.id


async def _persist_model_save(db, version):
    from shared.audit.logger import audit

    version.git_save_attempts = 1
    db.add(version)
    await db.flush()
    await audit(db, action="model.save", severity="info", target_type="model",
                target_id=version.model_id, detail={"version_number": version.version_number}, force=True)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_certification_before_first_save_cannot_override_the_saved_draft():
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, ModelVersion, NamedSet, NamedSetVersion
    from src.api.named_sets import _create_version, _named_set_version_snapshot
    from src.named_set_deploy_resolver import resolve_served_named_sets

    async with _isolated_schema() as (factory, _):
        _, model_id, set_id = await _seed_set(factory, "Regions")
        async with factory() as saving:
            save_started = await saving.scalar(select(func.now()))
            async with factory() as decision:
                await acquire_model_definition_lock(decision, model_id)
                ns = await decision.get(NamedSet, set_id)
                ns.certification_status = "certified"
                await _create_version(decision, ns, _USER.email, "Certified", explicit_certification=True)
                await decision.commit()
            async with factory() as editing:
                await acquire_model_definition_lock(editing, model_id)
                ns = await editing.get(NamedSet, set_id)
                ns.certification_status = "draft"
                ns.description = "Unreviewed region list"
                await _create_version(editing, ns, _USER.email, "Updated: description")
                await editing.commit()
            await acquire_model_definition_lock(saving, model_id)
            ns = await saving.get(NamedSet, set_id)
            saved = ModelVersion(
                model_id=model_id, version_number=1, created_by=_USER.email,
                snapshot_json={"named_sets": [{"id": str(set_id), **_named_set_version_snapshot(ns)}]},
            )
            saving.add(saved)
            await saving.flush()
            (await saving.get(Model, model_id)).deployed_version_id = saved.id
            event = await saving.scalar(select(NamedSetVersion).where(
                NamedSetVersion.named_set_id == set_id, NamedSetVersion.version_number == 1,
            ))
            assert saved.created_at == save_started < event.changed_at
            await saving.commit()
        async with factory() as db:
            model = await db.get(Model, model_id)
            ns = await db.get(NamedSet, set_id)
            assert await resolve_served_named_sets(db, model, [ns]) == ([], [])


# ---------------------------------------------------------------------------
# Bug-10205 (FMS-04)
# ---------------------------------------------------------------------------


async def _check_sql_list_preview_refresh_and_live_membership_share_the_returned_members(monkeypatch, *, factory, schema, router, xmla):
    """Preview matches live membership and logs demand."""
    from starlette.requests import Request
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, ModelVersion, NamedSet, QueryLog
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.query_log_client_kinds import is_optimizer_workload
    from shared.schemas.domains.governance_advanced import NamedSetCreate, NamedSetUpdate
    from shared.tests.named_set_boundary import named_set_model
    from src.api import named_sets
    from src.auth.middleware import CurrentUser

    async with named_set_model(aggregation='sum', facts=[('UK', 'North', 1), ('UK', 'North', 2), (None, 'North', 100), ('US', 'North', 4)], schema=schema) as config:
        model_id, project_id = uuid.UUID(config["model_id"]), uuid.UUID(config["project_id"])
        user = CurrentUser(user_id="modeler", tenant_id="isolated", role="tenant_admin",
                           email="modeler@example.test", raw_token="fixture")

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        async def publish_lists(version_number):
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                version = ModelVersion(
                    model_id=model_id, version_number=version_number, created_by=user.email,
                    snapshot_json=await snapshot_model(model_id, db),
                )
                await _persist_model_save(db, version)
                model.deployed_version_id = version.id
                model.deploy_epoch += 1
                await db.commit()

        monkeypatch.setattr(named_sets, "get_tenant_db", tenant_db)
        created = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="ChosenCountries", list_type="sql_fixed", builder_definition={
                "type": "sql_query", "query": "SELECT customer FROM sales", "data_type": "string"}), user)
        blank = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="@@Board", list_type="dynamic_top_n", builder_definition={
                "type": "topN", "entity": "customer", "measure": "value", "count": 1}), user)
        await publish_lists(2)
        async with factory() as db:
            version = await db.get(ModelVersion, (await db.get(Model, model_id)).deployed_version_id)
            published = next(row for row in version.snapshot_json["named_sets"] if row["id"] == str(blank.id))
            assert published["name"] == "@@Board"
        execute = _query_for_model(router, model_id)
        async_client = httpx.AsyncClient
        real_execute = named_sets._execute_via_router

        async def forward_execute(request):
            body = json.loads(request.content)
            sql = body.pop("raw_query")
            body.pop("model_id")
            return httpx.Response(200, json=await execute(sql, **body))

        async def router_seam(*args, **kwargs):
            with monkeypatch.context() as bridge:
                bridge.setattr(named_sets.httpx, "AsyncClient", lambda **options: async_client(
                    transport=httpx.MockTransport(forward_execute), **options,
                ))
                return await real_execute(*args, **kwargs)

        monkeypatch.setattr(named_sets, "_execute_via_router", router_seam)
        request = Request({"type": "http", "headers": []})
        for deployed in (False, True):
            preview = await named_sets.preview_named_set(project_id, model_id, created.id, request,
                persona_id=None, deployed_only=deployed, current_user=user, client_kind="plugin")
            assert [item["key"] for item in preview.items] == ["UK", None, "US"]
            assert (preview.total_count, preview.truncated, preview.warnings) == (3, False, [])
            mdx_preview = await named_sets.preview_named_set(project_id, model_id, blank.id, request,
                persona_id=None, deployed_only=deployed, current_user=user)
            assert [item["key"] for item in mdx_preview.items] == [None]
            assert [item["caption"] for item in mdx_preview.items] == ["(blank)"]
            assert (mdx_preview.total_count, mdx_preview.warnings) == (1, [])
        refreshed = await named_sets.refresh_named_list(project_id, model_id, created.id, request, user)
        assert refreshed.builder_definition["members"] == ["UK", None, "US"]
        async with factory() as db:
            logs = (await db.execute(select(QueryLog.client_kind, QueryLog.route_type).where(
                QueryLog.model_id == model_id, QueryLog.raw_query.ilike("%select customer from sales%"),
            ))).all()
            assert {kind for kind, _ in logs} >= {"plugin", "maintenance"}
            assert any(kind == "plugin" and is_optimizer_workload(client_kind=kind, route_type=route)
                       for kind, route in logs)
        reopened = await named_sets.get_named_set(
            project_id, model_id, created.id, request, persona_id=None, current_user=user,
        )
        rule = reopened.builder_definition
        assert {"members", "refresh_context"}.isdisjoint(rule)
        await named_sets.update_named_set(project_id, model_id, created.id, NamedSetUpdate(
            description="Updated description", builder_definition=rule,
        ), user)
        async with factory() as db:
            stored = await db.get(NamedSet, created.id)
            assert stored.description == "Updated description"
            assert stored.builder_definition == refreshed.builder_definition
        await named_sets.revert_named_set_version(project_id, model_id, created.id, 1, user)
        async with factory() as db:
            stored = await db.get(NamedSet, created.id)
            assert stored.description is None
            assert stored.builder_definition == refreshed.builder_definition
        await named_sets.update_named_set(project_id, model_id, created.id, NamedSetUpdate(
            builder_definition={**refreshed.builder_definition,
                                "query": "SELECT customer FROM sales WHERE value > 2"},
        ), user)
        async with factory() as db:
            definition = (await db.get(NamedSet, created.id)).builder_definition
            assert {"members", "refresh_context", "last_refreshed_at"}.isdisjoint(definition)
            assert definition["saved_query"] != refreshed.builder_definition["saved_query"]
        answer = await execute("SELECT customer FROM sales WHERE customer IN (@ChosenCountries) GROUP BY customer ORDER BY customer")
        assert answer["rows"] == [{"customer": "UK"}, {"customer": "US"}, {"customer": None}]
        from defusedxml import ElementTree as ET
        body = await xmla({**config, 'sets': [{**blank.model_dump(mode='json'), 'bind_dimension': 'customer'}], 'statement': 'SELECT {[Measures].[value]} ON 0, [@@Board] ON 1 FROM [sales]'})
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["(blank)"]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [100]
        # Bug-11825: preview identities precede presentation. NULL,
        # empty text and literal '(blank)' are three returned groups.
        async with factory() as db:
            await db.execute(text("INSERT INTO orders VALUES ('','North',50),('(blank)','North',25)"))
            await db.commit()
        distinct = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="DistinctBlankGroups", list_type="dynamic_top_n", builder_definition={
                "type": "topN", "entity": "customer", "measure": "value", "count": 3}), user)
        fixed = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="MissingOrEmpty", list_type="sql_fixed", builder_definition={
                "type": "fixedMembers", "dimension": "customer", "data_type": "string",
                "members": [None, ""]}), user)
        await publish_lists(3)
        for operator, expected in (("IN", {None, ""}), ("NOT IN", {"UK", "US", "(blank)"})):
            answer = await execute(
                f"SELECT customer FROM sales WHERE customer {operator} (@MissingOrEmpty) GROUP BY customer",
            )
            assert {row["customer"] for row in answer["rows"]} == expected
        assert fixed.builder_definition["members"] == [None, ""]
        for deployed in (False, True):
            preview = await named_sets.preview_named_set(project_id, model_id, distinct.id, request,
                persona_id=None, deployed_only=deployed, current_user=user)
            assert [item["key"] for item in preview.items] == [None, "", "(blank)"]
            assert preview.total_count == 3 and not preview.warnings


async def _check_filter_membership_is_complete_on_preview_sql_and_xmla(monkeypatch, member_count, current_cap, *, factory, schema, router, xmla):
    """Matrix row 9: a saved cap+1 probe must never become partial membership."""
    from defusedxml import ElementTree as ET
    from starlette.requests import Request
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, ModelVersion
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.domains.governance_advanced import NamedSetCreate
    from shared.tests.named_set_boundary import named_set_model
    from src.api import named_sets
    from src.auth.middleware import CurrentUser

    facts = [(f"Customer {index}", "North", 10) for index in range(member_count)]
    async with named_set_model(aggregation='sum', facts=facts, schema=schema) as config:
        model_id, project_id = uuid.UUID(config["model_id"]), uuid.UUID(config["project_id"])
        async def tenant_db(_tenant):
            async with factory() as db:
                yield db
        monkeypatch.setattr(named_sets, "get_tenant_db", tenant_db)
        monkeypatch.setattr(named_sets._settings, "NAMED_LIST_MEMBER_CAP", 2)
        user = CurrentUser(user_id="modeler", tenant_id="isolated", role="tenant_admin",
                           email="modeler@example.test", raw_token="fixture")
        created = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="QualifyingCustomers", list_type="sql_fixed", builder_definition={
                "type": "filter", "entity": "customer", "data_type": "string",
                "conditions": [{"field": "value", "operator": ">", "value": 0}]}), user)
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            version = await db.get(ModelVersion, (await db.get(Model, model_id)).deployed_version_id)
            version.snapshot_json = await snapshot_model(model_id, db)
            served = next(row for row in version.snapshot_json["named_sets"] if row["id"] == str(created.id))
            await db.commit()
        monkeypatch.setattr(named_sets._settings, "NAMED_LIST_MEMBER_CAP", current_cap)
        monkeypatch.setenv("NAMED_LIST_MEMBER_CAP", str(current_cap))
        execute = _query_for_model(router, model_id)
        async def router_seam(_model, sql, _bearer, **scope):
            return await execute(sql, **scope)
        monkeypatch.setattr(named_sets, "_execute_via_router", router_seam)
        failures = {}
        for deployed in (False, True):
            try:
                preview = await named_sets.preview_named_set(project_id, model_id, created.id,
                    Request({"type": "http", "headers": []}), persona_id=None,
                    deployed_only=deployed, current_user=user)
                effective_cap = 2 if deployed else current_cap
                if member_count > effective_cap:
                    assert not preview.items and any("cap" in warning.lower() for warning in preview.warnings), preview
                else:
                    assert sorted(item["key"] for item in preview.items) == sorted(c for c, _, _ in facts)
                    assert not preview.warnings
            except AssertionError as exc:
                failures["D" if deployed else "P"] = str(exc)
        try:
            statement = "SELECT customer FROM sales WHERE customer IN (@QualifyingCustomers) GROUP BY customer"
            if member_count > 2:
                refused = await execute(statement, expected_error="2")
                assert "maximum" in refused["error"] or "member cap" in refused["error"], refused
            else:
                result = await execute(statement)
                assert sorted(row["customer"] for row in result["rows"]) == sorted(c for c, _, _ in facts)
        except AssertionError as exc:
            failures["S"] = str(exc)
        try:
            body = await xmla({**config, 'sets': [{**served, 'list_type': 'filtered', 'bind_dimension': 'customer'}], 'statement': 'SELECT {[Measures].[value]} ON 0, [QualifyingCustomers] ON 1 FROM [sales]'})
            root = ET.fromstring(body)
            if member_count > 2:
                assert any(el.tag.endswith("Fault") for el in root.iter()) and "member cap (2)" in body, body
            else:
                ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
                assert not any(el.tag.endswith("Fault") for el in root.iter()), body
                assert sorted(el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")) == sorted(c for c, _, _ in facts)
        except AssertionError as exc:
            failures["X"] = str(exc)
        assert not failures, failures


async def _report(project_id, model_id, set_id):
    from shared.schemas.domains.governance_advanced import EntityUsageCreate
    from src.api.named_sets import report_named_set_usage
    from src.auth.middleware import CurrentUser

    # Authoring authority, so the draft set is reported without a persona bind.
    reporter = CurrentUser(user_id=_USER.user_id, tenant_id=_USER.tenant_id, role="tenant_admin",
                           email=_USER.email, raw_token=_USER.raw_token, account_id=_USER.account_id)
    return await report_named_set_usage(
        project_id, model_id, set_id,
        EntityUsageCreate(workbook_id="wb", usage_type="formula"), reporter,
    )


async def _usage_count(factory, set_id) -> int:
    from shared.db.models import NamedSetUsage

    async with factory() as s:
        return (await s.execute(
            select(func.count()).select_from(NamedSetUsage)
            .where(NamedSetUsage.named_set_id == set_id)
        )).scalar_one()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_usage_for_set_deleted_after_lookup_is_acknowledged(tenant_schema_pool):
    from shared.db.models import NamedSet

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_id = await _seed_set(factory, "Regions")

        async def _delete_parent_after_lookup(cls, obj):
            if cls is NamedSet and obj is not None:
                async with factory() as rival:  # a concurrent revert/delete
                    await rival.execute(
                        text("DELETE FROM named_sets WHERE id = :i"), {"i": set_id}
                    )
                    await rival.commit()

        with _endpoint_db(factory, on_get=_delete_parent_after_lookup):
            ack = await _report(project_id, model_id, set_id)

        assert ack.usage_type == "formula" and ack.workbook_id == "wb"
        assert await _usage_count(factory, set_id) == 0


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_rotation_failure_keeps_the_report_and_session_usable(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_id = await _seed_set(factory, "Regions")

        async def _fail_rotation(db, real_execute, stmt):
            if "OFFSET" in str(stmt).upper():
                await real_execute(text("SELECT 1 / 0"))  # real PG error

        with _endpoint_db(factory, on_execute=_fail_rotation):
            ack = await _report(project_id, model_id, set_id)

        assert ack.usage_type == "formula"
        assert await _usage_count(factory, set_id) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_rotation_bounds_rows_per_user_per_set(tenant_schema_pool, monkeypatch):
    import src.api.named_sets as named_sets

    monkeypatch.setattr(named_sets, "_USAGE_CAP_PER_USER_PER_SET", 3)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_id = await _seed_set(factory, "Regions")
        with _endpoint_db(factory):
            for _ in range(5):
                await _report(project_id, model_id, set_id)
        assert await _usage_count(factory, set_id) == 3


# ---------------------------------------------------------------------------
# Bug-10206 (FMS-05)
# ---------------------------------------------------------------------------


def _snap(name: str) -> dict:
    return {
        "name": name, "display_name": None, "description": None,
        "display_folder": None, "expression": "", "builder_definition": None,
        "list_type": "sql_fixed", "scope": 1, "dimensions": None,
        "certification_status": "draft",
    }


async def _revert(project_id, model_id, set_id, version_number):
    from src.api.named_sets import revert_named_set_version

    return await revert_named_set_version(
        project_id, model_id, set_id, version_number, _USER,
    )


async def _set_state(factory, set_id):
    from shared.db.models import NamedSet, NamedSetVersion

    async with factory() as s:
        ns = await s.get(NamedSet, set_id)
        count = (await s.execute(
            select(func.count()).select_from(NamedSetVersion)
            .where(NamedSetVersion.named_set_id == set_id)
        )).scalar_one()
        return ns.name, ns.certification_status, count


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize(("restored_name", "conflict_kind"), [
    ("RegionalSelection", "named_set"),
    ("RegionalSelection", "prefixed_mdx_set"),
    ("Top 10 Channels by Volume", "named_set"),
    ("Top 10 Channels by Volume", "named_query"),
])
async def test_revert_to_name_now_held_by_another_set_is_409_without_change(
    tenant_schema_pool, restored_name, conflict_kind,
):
    from shared.db.models import NamedQuery, NamedSet

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_a = await _seed_set(
            factory, "RegionalSelectionV2", versions=[_snap(restored_name)],
        )
        async with factory() as s:
            if conflict_kind != "named_query":
                # Bug-18455: a deployment gives Board and @Board the same reference.
                prefixed = conflict_kind == "prefixed_mdx_set"
                s.add(NamedSet(
                    id=uuid.uuid4(), model_id=model_id,
                    name=f"@{restored_name.lower()}" if prefixed else restored_name,
                    expression="", list_type="advanced_mdx" if prefixed else "sql_fixed",
                    certification_status="draft",
                ))
            else:
                s.add(NamedQuery(
                    id=uuid.uuid4(), model_id=model_id, name=f"@{restored_name}",
                    definition_sql="SELECT * FROM sales", shape="projection",
                    certification_status="draft",
                ))
            await s.commit()

        with _endpoint_db(factory):
            with pytest.raises(HTTPException) as exc_info:
                await _revert(project_id, model_id, set_a, 1)

        assert exc_info.value.status_code == 409
        assert restored_name in exc_info.value.detail
        assert await _set_state(factory, set_a) == ("RegionalSelectionV2", "draft", 1)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize(("held", "wanted"), [("Board", "@board"), ("@Board", "board")])
async def test_sets_with_one_deployed_reference_are_refused_at_every_save(
    tenant_schema_pool, held, wanted,
):
    """Bug-18455: Board and @Board share one reference, and a deployment with both serves neither."""
    from shared.schemas.domains.governance_advanced import (
        NamedSetCreate, NamedSetRecovery, NamedSetUpdate,
    )
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Dimension
    from src.api import named_sets

    def mdx(name):
        return NamedSetCreate(name=name, expression="{[region].[region].&[North]}", list_type="advanced_mdx")

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, _other_id = await _seed_set(factory, "Other")
        async with factory() as s:
            await acquire_model_definition_lock(s, model_id)
            s.add(Dimension(model_id=model_id, name="region"))
            await s.commit()
        with _endpoint_db(factory), patch(
            "src.api.named_sets._model_source_system", return_value=None,
        ):
            first = await named_sets.create_named_set(project_id, model_id, mdx(held), _USER)
            # A doubled prefix is a different MDX name.
            await named_sets.create_named_set(project_id, model_id, mdx("@@Board"), _USER)

            async def refused(call):
                with pytest.raises(HTTPException) as error:
                    await call
                assert error.value.status_code == 409
                assert f"'{held}'" in error.value.detail

            await refused(named_sets.create_named_set(project_id, model_id, mdx(wanted), _USER))
            # Changing only the case or the prefix of its own name is not a collision.
            renamed = await named_sets.update_named_set(
                project_id, model_id, first.id, NamedSetUpdate(name=wanted), _USER)
            assert renamed.name == wanted
            await named_sets.update_named_set(
                project_id, model_id, first.id, NamedSetUpdate(name=held), _USER)

            other = await named_sets.create_named_set(project_id, model_id, mdx("Spare"), _USER)
            await refused(named_sets.update_named_set(
                project_id, model_id, other.id, NamedSetUpdate(name=wanted), _USER))

            deletion = await named_sets.delete_named_set(
                project_id, model_id, first.id, _USER, recoverable=True)
            recovery = NamedSetRecovery.model_validate(json.loads(deletion.body))
            await named_sets.update_named_set(
                project_id, model_id, other.id, NamedSetUpdate(name=wanted), _USER)
            with pytest.raises(HTTPException) as error:
                await named_sets.restore_deleted_named_set(project_id, model_id, recovery, _USER)
            assert error.value.status_code == 409 and f"'{wanted}'" in error.value.detail


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("restored_name", [
    "RegionalSelection",
    "Top 10 Channels by Volume",
])
async def test_valid_revert_restores_name_and_appends_history(tenant_schema_pool, restored_name):
    from shared.schemas.domains.governance_advanced import NamedSetRecovery
    from src.api import named_sets

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_a = await _seed_set(
            factory, "RegionalSelectionV2",
            versions=[_snap(restored_name), _snap("@@Invalid"), _snap(" Padded Name")],
        )
        with _endpoint_db(factory), patch(
            "src.api.named_sets._model_source_system", return_value=None,
        ):
            for invalid_version in (2, 3):
                with pytest.raises(HTTPException) as refused:
                    await _revert(project_id, model_id, set_a, invalid_version)
                assert refused.value.status_code == 422
                assert "Named List" in refused.value.detail
                assert await _set_state(factory, set_a) == ("RegionalSelectionV2", "draft", 3)

            reverted = await _revert(project_id, model_id, set_a, 1)
            assert reverted.name == restored_name
            assert await _set_state(factory, set_a) == (restored_name, "draft", 4)

            deletion = await named_sets.delete_named_set(
                project_id, model_id, set_a, _USER, recoverable=True,
            )
            recovery = NamedSetRecovery.model_validate(json.loads(deletion.body))
            restored = await named_sets.restore_deleted_named_set(
                project_id, model_id, recovery, _USER,
            )
            assert restored.id == set_a
            assert restored.name == restored_name


# ---------------------------------------------------------------------------
# Bug-11068: a revert to a version saved without its definition succeeds and
# the list is reported in Model Health; saving it again that way is refused.
# ---------------------------------------------------------------------------


def _top_n_snap(name: str, builder_definition: dict | None) -> dict:
    return {
        "name": name, "display_name": None, "description": None,
        "display_folder": None,
        "expression": "TopCount([region].[region].Members, 5, [Measures].[amount])",
        "builder_definition": builder_definition,
        "list_type": "dynamic_top_n", "scope": 1, "dimensions": None,
        "certification_status": "draft",
    }


async def _open_alerts(factory, model_id):
    from shared.semantic.model_alerts import list_open_alerts

    async with factory() as s:
        return [
            (a.category, a.related_object_type, a.related_object_id, a.title, a.detail)
            for a in await list_open_alerts(s, model_id=model_id)
        ]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_revert_to_a_version_without_its_definition_succeeds_and_is_reported(
    tenant_schema_pool,
):
    from starlette.requests import Request
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Dimension, Measure, NamedSet
    from shared.schemas.domains.governance_advanced import NamedSetUpdate
    from src.api.named_sets import preview_named_set, update_named_set

    definition = {
        "type": "topN", "entity": "region", "count": 5, "measure": "amount",
        "direction": "top",
    }
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id, set_id = await _seed_set(
            factory, "Top Regions",
            versions=[_top_n_snap("Top Regions", None)],
        )
        async with factory() as s:
            await acquire_model_definition_lock(s, model_id)
            ns = await s.get(NamedSet, set_id)
            ns.list_type = "dynamic_top_n"
            ns.builder_definition = definition
            ns.expression = _top_n_snap("Top Regions", None)["expression"]
            s.add(Dimension(model_id=model_id, name="region"))
            s.add(Measure(model_id=model_id, name="amount", default_agg="sum"))
            await s.commit()

        metadata = {"dimensions": ["region"], "measures": ["amount"]}
        with _endpoint_db(factory), patch(
            "src.api.named_sets._model_source_system", return_value=None,
        ), patch(
            "src.api.named_sets._get_model_metadata", return_value=metadata,
        ), patch(
            "src.api.named_sets.caller_has_role", return_value=True,
        ), patch(
            # No persona: the stand-in user carries no persona claims.
            "src.api.named_sets.resolve_effective_persona", return_value=None,
        ):
            # 1. The revert succeeds and the stored list has no definition.
            await _revert(project_id, model_id, set_id, 1)
            async with factory() as s:
                ns = await s.get(NamedSet, set_id)
                assert (ns.list_type, ns.builder_definition) == ("dynamic_top_n", None)

            # 2. Model Health lists it, by name, with how to repair it.
            alerts = await _open_alerts(factory, model_id)
            assert len(alerts) == 1
            category, object_type, object_id, title, detail = alerts[0]
            assert (object_type, object_id) == ("named_set", set_id)
            assert "'Top Regions'" in title
            assert "has no structured definition" in detail
            assert "open the list in the list editor" in detail

            # 3. Its preview says the same; it does not read as an empty list.
            request = Request({"type": "http", "headers": []})
            preview = await preview_named_set(
                project_id, model_id, set_id, request,
                persona_id=None, deployed_only=False, current_user=_USER,
            )
            assert preview.items == []
            assert preview.warnings == [detail]
            assert preview.explanation == detail

            # 4. Saving it again without a definition is refused.
            with pytest.raises(HTTPException) as refused:
                await update_named_set(
                    project_id, model_id, set_id,
                    NamedSetUpdate(description="still no definition"), _USER,
                )
            assert refused.value.status_code == 422
            assert "'Top Regions'" in refused.value.detail
            assert len(await _open_alerts(factory, model_id)) == 1

            # 5. Saving it with its definition repairs it and closes the report.
            await update_named_set(
                project_id, model_id, set_id,
                NamedSetUpdate(builder_definition=definition), _USER,
            )
            async with factory() as s:
                saved = dict((await s.get(NamedSet, set_id)).builder_definition)
                assert '"region"' in saved.pop("saved_query")
                assert saved == definition
            assert await _open_alerts(factory, model_id) == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("builder_type", ["topN", "filter"])
@pytest.mark.parametrize("operation", ["create", "patch", "list_save", "model_save"])
@pytest.mark.parametrize("dimension,measure,conflict", [
    ("Amount", "Amount", True),
    ("amount", "Amount", True),
    ("Straße", "STRASSE", False),
])
async def test_calculated_list_save_preserves_named_field_identity(monkeypatch, builder_type, dimension, measure, conflict, operation):
    """Bug-11957/Bug-11960/Bug-11970: refuse ambiguity before persisting."""
    from shared.db.models import Dimension, Measure, NamedSet
    from shared.schemas.domains.governance_advanced import NamedSetCreate, NamedSetUpdate
    from src.api import named_sets, versions
    from unittest.mock import AsyncMock
    from src.api._model_lock import acquire_model_definition_lock

    async with _isolated_schema() as (factory, _schema):
        project_id, model_id, _ = await _seed_set(factory, "Existing")
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            db.add_all([
                Dimension(model_id=model_id, name=dimension),
                Measure(model_id=model_id, name=measure, default_agg="sum"),
            ])
            await db.commit()
        body = NamedSetCreate(
            name="TopAmount", list_type="sql_fixed",
            builder_definition={"type": builder_type, "entity": dimension,
                                "measure": measure, "count": 1,
                                "conditions": [{"field": measure, "operator": ">", "value": 100}],
                                "data_type": "number"},
        )
        created = None
        if operation != "create":
            # A previously deployed version can carry a definition that the
            # current authoring rule refuses. Save must never re-publish it.
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                row = NamedSet(id=uuid.uuid4(), model_id=model_id, name=body.name,
                               expression="", list_type="sql_fixed", builder_definition=body.builder_definition)
                db.add(row)
                await db.commit()
                set_id = row.id

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
        monkeypatch.setattr("shared.model_snapshot.consistent_read.get_tenant_snapshot_session_factory", AsyncMock(return_value=factory))
        async def save():
            if operation == "create":
                return await named_sets.create_named_set(project_id, model_id, body, _USER)
            if operation == "model_save":
                return await versions._consistent_snapshot("t", model_id)
            return await named_sets.update_named_set(project_id, model_id, set_id,
                NamedSetUpdate(**({"builder_definition": body.builder_definition} if operation == "patch"
                                  else {"description": "Save"})), _USER)

        with _endpoint_db(factory):
            if conflict:
                with pytest.raises(HTTPException) as refused:
                    await save()
                assert refused.value.status_code == 409
                assert f"name conflicts with dimension '{dimension}'" in refused.value.detail
            else:
                created = await save()
                definition = (next(row for row in created["named_sets"] if row["id"] == str(set_id))["builder_definition"]
                              if operation == "model_save" else created.builder_definition)
                assert definition["saved_query"]
        async with factory() as db:
            assert sorted((await db.execute(select(NamedSet.name))).scalars().all()) == (
                ["Existing"] if conflict and operation == "create" else ["Existing", "TopAmount"]
            )
            if not conflict and operation != "model_save":
                assert (await db.get(NamedSet, created.id)).builder_definition["saved_query"]


async def _check_saved_calculated_lists_use_deployed_measure_semantics(monkeypatch, builder_type, list_type, aggregation, threshold, expected, *, factory, schema, router, xmla):
    """Bug-11952: real create, Save, Deploy, bind, rewrite and PostgreSQL rows.

    A has (1,1,100), B has (30,30). SUM ranks A; p50 ranks B. p90(A)=80.2,
    so neither member passes >90, whereas SUM would wrongly include A.
    SUM/AVG guards retain A=(60,60), B=(100): SUM selects A, AVG selects B
    after the default is changed between list creation and model Save/Deploy.
    Only service network/operational hooks are isolated. The router runs in
    its own interpreter because both services own a `src` package.
    """
    from unittest.mock import AsyncMock
    from shared.config.resolver import _default_for_key
    from shared.db.models import DataSource, Dimension, Measure, Model, ModelColumn, ModelTable, ModelVersion, NamedSet, ProjectConnection, FactGroup, FactGroupTableBinding, Persona, RowSecurityRule
    from shared.schemas.domains.governance_advanced import NamedSetCreate, NamedSetUpdate
    from src.api import named_sets, versions
    from src.auth.middleware import CurrentUser

    from shared.security.credential_crypto import encrypt_json
    from sqlalchemy.engine import make_url
    from starlette.requests import Request

    persona_id = None
    rule_id = None
    async with factory() as db:
        model_id = await _seed_model(db)
        model = await db.get(Model, model_id)
        model.slug = "sales"
        project_id = model.project_id
        endpoint = make_url(_DB_URL)
        credentials = {"host": endpoint.host, "port": endpoint.port or 5432, "database": endpoint.database,
                       "user": endpoint.username, "password": endpoint.password}
        connection = ProjectConnection(id=uuid.uuid4(), project_id=project_id, display_name="Source", connection_type="postgresql", encrypted_credentials=encrypt_json(credentials), config={})
        db.add(connection)
        await db.flush()
        source = DataSource(id=uuid.uuid4(), model_id=model_id, project_connection_id=connection.id, display_name="Source", source_type="postgresql")
        db.add(source)
        await db.flush()
        table = ModelTable(id=uuid.uuid4(), model_id=model_id, source_id=source.id,
                           table_type="fact", physical_name=f"{schema}.orders", alias="orders", display_name="Orders")
        db.add(table)
        await db.flush()
        group = FactGroup(id=uuid.uuid4(), model_id=model_id, name="Orders", slug="orders")
        db.add(group)
        await db.flush()
        db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table.id))
        customer = ModelColumn(id=uuid.uuid4(), model_table_id=table.id, column_name="customer", data_type="text")
        amount = ModelColumn(id=uuid.uuid4(), model_table_id=table.id, column_name="amount", data_type="numeric")
        snap_date = ModelColumn(id=uuid.uuid4(), model_table_id=table.id, column_name="snap_date", data_type="date")
        db.add_all([customer, amount, snap_date])
        await db.flush()
        measure = Measure(id=uuid.uuid4(), model_id=model_id, name="value", source_column_id=amount.id,
                          default_agg="sum", data_type="numeric")
        db.add_all([measure, Dimension(model_id=model_id, name="customer", source_column_id=customer.id)])
        db.add(Dimension(model_id=model_id, name="snap_date", source_column_id=snap_date.id,
                         is_time_dim=True, time_grain="day"))
        await db.execute(text("CREATE TABLE orders (customer text, amount numeric, snap_date date DEFAULT '2026-01-01')"))
        rows = (
            "('A',100),('B',1000)" if aggregation == "rls" else
            "('A',60),('A',60),('B',100)" if aggregation in {"sum", "avg", "calculated"}
            else "('A',1),('A',1),('A',1),('B',10),('B',20)" if aggregation in {"count", "count_distinct"}
            else "('A',1),('A',1),('A',100),('B',30),('B',30)"
        )
        if aggregation == "closing":
            await db.execute(text("INSERT INTO orders VALUES "
                "('A',100,'2026-01-01'),('A',50,'2026-01-01'),('A',10,'2026-01-02'),"
                "('B',5,'2026-01-01'),('B',30,'2026-01-02'),('B',30,'2026-01-02')"))
        else:
            await db.execute(text("INSERT INTO orders (customer,amount) VALUES " + rows))
        if aggregation == "rls":
            persona_id, rule_id = uuid.uuid4(), uuid.uuid4()
            db.add(Persona(id=persona_id, model_id=model_id, name="Analyst", slug="analyst",
                           bypass_row_security=False))
            db.add(RowSecurityRule(id=rule_id, model_id=model_id, name="Caller A",
                dimension_path="customer", rule_type="role_predicate",
                predicate_expression="in('customer', 'A')", applies_to_roles=["tenant_admin"], is_enabled=True))
        await db.commit()

    async def tenant_db(_tenant):
        async with factory() as db:
            yield db

    async def defaults(key, **_kwargs):
        return _default_for_key(key)

    monkeypatch.setattr(named_sets, "get_tenant_db", tenant_db)
    monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
    monkeypatch.setattr("shared.model_snapshot.consistent_read.get_tenant_snapshot_session_factory", AsyncMock(return_value=factory))
    monkeypatch.setattr("shared.config.resolver.get_setting", defaults)
    for hook in ("_evict_query_router_cache", "emit_webhook", "trigger_predictive_cold_start"):
        monkeypatch.setattr(versions, hook, AsyncMock())
    monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_a, **_kw: None)
    user = CurrentUser(user_id="modeler", tenant_id="isolated", email="modeler@example.test", role="tenant_admin", raw_token="fixture")
    definition = {"type": builder_type, "entity": "customer", "measure": "value", "count": 1,
                  "data_type": "string", "conditions": [{"field": "value", "operator": ">", "value": threshold}]}
    created = await named_sets.create_named_set(project_id, model_id,
        NamedSetCreate(name="ChosenCustomers", list_type=list_type, builder_definition=definition), user)
    sql_list = created
    if list_type != "sql_fixed":
        sql_list = await named_sets.create_named_set(project_id, model_id,
            NamedSetCreate(name="SqlCustomers", list_type="sql_fixed", builder_definition=definition), user)
    # Bug-11926/Bug-11955: the default changes after the list was created,
    # before Save/Deploy. The deployed snapshot must pin the new default.
    async with factory() as db:
        current = await db.get(Measure, measure.id)
        current.default_agg = "sum" if aggregation in {"closing", "calculated", "rls"} else aggregation
        if aggregation == "closing":
            current.semi_additive_behavior = "last_non_empty"
            current.date_dimension_column_id = snap_date.id
            current.is_additive = False
        if aggregation == "calculated":
            db.add(Measure(model_id=model_id, name="base", source_column_id=amount.id,
                           default_agg="avg", data_type="numeric", is_additive=False))
            current.source_column_id = None
            current.measure_type = "calculated"
            current.expression = 'measure("base") / 2'
            current.calc_agg_mode = "expression_as_written"
        await db.commit()
    # Existing definitions with explicit SUM are repaired by ordinary list
    # Save, even when the PATCH omits the builder definition.
    async with factory() as db:
        row = await db.get(NamedSet, created.id)
        row.builder_definition = {**definition, "saved_query": 'SELECT customer, SUM(value) FROM sales GROUP BY customer'}
        await db.commit()
    repaired = await named_sets.update_named_set(project_id, model_id, created.id,
        NamedSetUpdate(description="saved"), user)
    assert repaired.builder_definition["saved_query"] != 'SELECT customer, SUM(value) FROM sales GROUP BY customer'
    # Model Save independently repairs an old query in the immutable
    # snapshot, leaving the draft alone until an explicit Deploy.
    async with factory() as db:
        row = await db.get(NamedSet, created.id)
        row.builder_definition = {**definition, "saved_query": 'SELECT customer, SUM(value) FROM sales GROUP BY customer'}
        await db.commit()
    saved = await versions.create_version(project_id, model_id, versions.CreateVersionBody(summary="quantile lists"), user)
    deployed = await versions.deploy_model(project_id, model_id, versions.DeployBody(version_id=saved.id), user, system_db=None)
    assert deployed["deployed_version_id"] == str(saved.id)
    async with factory() as db:
        version = await db.get(ModelVersion, saved.id)
        served = next(row for row in version.snapshot_json["named_sets"] if row["id"] == str(created.id))
        saved_query = served["builder_definition"]["saved_query"]
        assert saved_query != 'SELECT customer, SUM(value) FROM sales GROUP BY customer'
        # The deployed default, not an unsaved draft change, governs.
        (await db.get(Measure, measure.id)).default_agg = "sum"
        await db.commit()

    execute = _query_for_model(router, model_id)
    async def router_seam(_model, sql, _bearer, **scope):
        return await execute(sql, **scope)

    monkeypatch.setattr(named_sets, "_execute_via_router", router_seam)
    if persona_id:
        # Replace only explain's HTTP transport; persona visibility is
        # decided by the real router's bind/explain owner.
        async def probe_seam(*, sql, persona_id, **_scope):
            await execute(sql, persona_id=persona_id, _explain=True)
            return True
        monkeypatch.setattr("src.api.named_set_visibility.probe_binds", probe_seam)
    for deployed_only in (False, True):  # P and D: real preview endpoint
        preview = await named_sets.preview_named_set(
            project_id, model_id, created.id, Request({"type": "http", "headers": []}),
            persona_id=persona_id, deployed_only=deployed_only, current_user=user,
        )
        assert not preview.warnings, preview.warnings
        assert sorted(item["key"] for item in preview.items) == expected
    # S: pre-parse list expansion re-enters the complete governed router.
    sql = f'SELECT customer FROM sales WHERE customer IN (@{sql_list.name}) GROUP BY customer'
    if expected:
        result = await execute(sql, persona_id=str(persona_id) if persona_id else None)
        assert sorted(row["customer"] for row in result["rows"]) == expected
        if rule_id:
            assert str(rule_id) in result["security_rules_applied"]
    else:
        # Named-lists law 11 deliberately refuses empty live SQL lists.
        await execute(sql, expected_error="no members")
    # X: transported MDX-set definition uses the same deployed SQL.
    config = {"model_id": str(model_id), "project_id": str(project_id), "slug": "sales",
        "dimensions": [{"id": "customer", "name": "customer", "data_type": "text"}],
        "measures": [{"id": str(measure.id), "name": "value", "default_agg": "sum" if aggregation in {"closing", "calculated", "rls"} else aggregation,
                      "semi_additive_behavior": "last_non_empty" if aggregation == "closing" else None}],
        "sets": [{**served, "list_type": "dynamic_top_n" if builder_type == "topN" else "filtered",
                  "bind_dimension": "customer"}],
        "statement": 'SELECT [ChosenCustomers] ON 0 FROM [sales]'}
    if persona_id:
        config["persona"] = {"id": str(persona_id), "slug": "analyst", "includes_hidden_columns": False}
    from defusedxml import ElementTree as ET
    placements = {
        "members": config["statement"],
        "axis_cells": 'SELECT {[Measures].[value]} ON 0, [ChosenCustomers] ON 1 FROM [sales]',
        "slicer": 'SELECT {[Measures].[value]} ON 0 FROM [sales] WHERE [ChosenCustomers]',
    }
    responses = await xmla({**config, 'statements': list(placements.values())})
    bodies = dict(zip(placements, responses, strict=True))
    body = bodies["members"]
    root = ET.fromstring(body)
    assert not any(el.tag.endswith("Fault") for el in root.iter()), body
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    assert sorted(el.text for el in root.findall(f".//{ns}Axis[@name='Axis0']//{ns}Caption")) == expected
    # The deployed preview and the relay execute the stored SQL text;
    # only ordinary model-name retargeting may change its formatting.
    import sqlglot
    saved_tree = sqlglot.parse_one(saved_query, read="postgres")
    assert sum(sqlglot.parse_one(call["raw_query"], read="postgres") == saved_tree
               for call in execute.calls) >= 3
    # X also consumes a set with displayed cells and as a slicer.
    # Keep both outcomes when either fails, so a member-only probe
    # cannot conceal an unsupported native cell aggregation.
    values = {
        "sum": {"A": 120, "B": 100}, "avg": {"A": 60, "B": 100},
        "p50": {"A": 1, "B": 30}, "p90": {},
        "count": {"A": 3, "B": 2}, "count_distinct": {"A": 1, "B": 2},
        "closing": {"A": 10, "B": 60},
        "calculated": {"A": 30, "B": 50},
        "rls": {"A": 100},
    }[aggregation]
    failures = {}
    for placement in ("axis_cells", "slicer"):
        try:
            body = bodies[placement]
            root = ET.fromstring(body)
            assert not any(el.tag.endswith("Fault") for el in root.iter()), body
            cell_values = [None if el.text is None else float(el.text)
                           for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")]
            if placement == "axis_cells":
                captions = [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")]
                assert sorted(captions) == expected
                assert cell_values == [values[member] for member in captions]
            else:
                # A slicer restricts the value of the displayed measure;
                # it does not remove that measure's query-axis tuple.
                # With no members its cell is EMPTY (XMLA nil), unlike
                # an empty rows axis, which has no cell coordinates.
                wanted = [None] if not expected else [sum(values[member] for member in expected)]
                assert cell_values == wanted
        except AssertionError as exc:
            failures[placement] = str(exc)
    assert not failures, failures


async def _check_imported_list_saved_queries_retarget_and_keep_report_population(monkeypatch, builder_type, *, factory, schema, router, xmla):
    """Rows 16/21: run the real import owner, then preview, SQL and XMLA.

    Model-file imports can carry a SQL-defined MDX set although the current
    authoring UI creates free-hand SQL as a SQL Named List. Both imported kinds
    must constrain their saved query before ranking, under the new model name.
    """
    from copy import deepcopy
    from defusedxml import ElementTree as ET
    from fastapi import Response
    from starlette.requests import Request
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Dimension, Measure, Model, ModelVersion, NamedSet
    from shared.model_snapshot.importer import prepare_snapshot_for_import
    from shared.model_snapshot.rehydrator import SnapshotSchemaError, rehydrate_into_live
    from shared.named_list_compiler import compile_definition
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.domains.governance_advanced import NamedSetCreate
    from shared.tests.named_set_boundary import named_set_model
    from src.api import named_sets
    from src.auth.middleware import CurrentUser

    async with named_set_model(aggregation='sum', facts=[('A', 'North', 100), ('B', 'North', 1), ('B', 'South', 1000)], schema=schema) as config:
        project_id, source_id = uuid.UUID(config["project_id"]), uuid.UUID(config["model_id"])

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(named_sets, "get_tenant_db", tenant_db)
        user = CurrentUser(user_id="modeler", tenant_id="isolated", role="tenant_admin",
                           email="modeler@example.test", raw_token="fixture")
        definition = ({"type": "topN", "entity": "customer", "measure": "value", "count": 1}
                      if builder_type == "topN" else {"type": "sql_query", "entity": "customer",
                          "query": "SELECT customer FROM sales GROUP BY customer ORDER BY SUM(value) DESC LIMIT 1"})
        definition["data_type"] = "string"
        await named_sets.create_named_set(project_id, source_id, NamedSetCreate(
            name="ImportedCustomers", list_type="sql_fixed", builder_definition=definition), user)
        async with factory() as db:
            original = await snapshot_model(source_id, db)
            # This is an import payload, validated and persisted by the
            # actual importer/rehydrator; no destination row is patched.
            mdx_set = deepcopy(original["named_sets"][0])
            mdx_set.update(id=str(uuid.uuid4()), name="ImportedExcelCustomers", list_type="dynamic_top_n")
            if builder_type == "topN":
                mdx_set["expression"] = " \n" + compile_definition(definition) + "\t "
                mdx_set["certification_status"] = "deprecated"
            original["named_sets"].append(mdx_set)
            copied_id = uuid.uuid4()
            mapping = {row["project_connection_id"]: row["project_connection_id"]
                       for row in original["data_sources"]}
            imported, missing = prepare_snapshot_for_import(
                original, new_model_id=copied_id, connection_mapping=mapping)
            assert not missing
            imported["model"]["slug"] = "copied_sales"
            db.add(Model(id=copied_id, project_id=project_id, slug="copied_sales",
                         display_name="Copied sales", seed=uuid.uuid4().hex))
            await db.flush()
            await acquire_model_definition_lock(db, copied_id)
            contradictory = deepcopy(imported)
            contradictory["named_sets"][1]["expression"] = "{[customer].[customer].&[A]}"
            with pytest.raises(SnapshotSchemaError, match="ImportedExcelCustomers.*must match"):
                async with db.begin_nested():
                    await rehydrate_into_live(copied_id, contradictory, db)
            colliding = deepcopy(imported)
            colliding["named_sets"][1]["name"] = "@importedcustomers"
            with pytest.raises(SnapshotSchemaError, match="ImportedCustomers.*@importedcustomers"):
                async with db.begin_nested():
                    await rehydrate_into_live(copied_id, colliding, db)
            await rehydrate_into_live(copied_id, imported, db)
            version_id = uuid.uuid4()
            published = ModelVersion(id=version_id, model_id=copied_id, version_number=1,
                                     snapshot_json=await snapshot_model(copied_id, db), created_by=user.email)
            await _persist_model_save(db, published)
            (await db.get(Model, copied_id)).deployed_version_id = version_id
            await db.commit()
            sql_list = (await db.execute(select(NamedSet).where(
                NamedSet.model_id == copied_id, NamedSet.name == "ImportedCustomers"))).scalar_one()
            excel_list = (await db.execute(select(NamedSet).where(
                NamedSet.model_id == copied_id, NamedSet.name == "ImportedExcelCustomers"))).scalar_one()
            assert excel_list.expression == mdx_set["expression"]
            dimensions = [{"id": str(row.id), "name": row.name, "data_type": "text"}
                          for row in (await db.execute(select(Dimension).where(Dimension.model_id == copied_id))).scalars()]
            measures = [{"id": str(row.id), "name": row.name, "default_agg": row.default_agg}
                        for row in (await db.execute(select(Measure).where(Measure.model_id == copied_id))).scalars()]
        execute = _query_for_model(router, copied_id)
        async def seam(_model, sql, _bearer, **scope):
            return await execute(sql, **scope)
        monkeypatch.setattr(named_sets, "_execute_via_router", seam)
        request = Request({"type": "http", "headers": []})
        catalogue = await named_sets.list_named_sets(
            project_id, copied_id, Response(), request, persona_id=None, reference_name=None,
            deployed_only=True, current_user=user,
        )
        assert sql_list.id in {entry.id for entry in catalogue}
        detail = await named_sets.get_named_set(
            project_id, copied_id, sql_list.id, request, persona_id=None, current_user=user,
            query_scope={"_field_surface": {"persona_id": None, "deployed_version_id": str(version_id)}},
        )
        assert detail.name == "ImportedCustomers"
        # D consumes the imported saved query, still naming sales.
        # Generated draft preview also rebuilds under copied_sales.
        for deployed in ([False, True] if builder_type == "topN" else [True]):
            preview = await named_sets.preview_named_set(project_id, copied_id, sql_list.id,
                Request({"type": "http", "headers": []}), persona_id=None,
                deployed_only=deployed, current_user=user)
            assert not preview.warnings, preview.warnings
            assert [row["key"] for row in preview.items] == ["B"]
        result = await execute('SELECT customer FROM copied_sales WHERE customer IN (@ImportedCustomers) GROUP BY customer')
        assert result["rows"] == [{"customer": "B"}]
        body = await xmla({'model_id': str(copied_id), 'project_id': str(project_id), 'slug': 'copied_sales', 'dimensions': dimensions, 'measures': measures, 'sets': [{'name': excel_list.name, 'list_type': excel_list.list_type, 'bind_dimension': 'customer', 'expression': excel_list.expression, 'builder_definition': excel_list.builder_definition}], 'statement': 'SELECT {[Measures].[value]} ON 0, [ImportedExcelCustomers] ON 1 FROM [copied_sales] WHERE ([region].[region].&[North])'})
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["A"]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [100]


def _query_for_model(router, model_id):
    async def execute(sql, **scope):
        return await router(sql, model_id=str(model_id), **scope)
    execute.calls = router.calls
    return execute


async def _check_named_set_consumer_security(monkeypatch, tmp_path, *, factory, schema, router, xmla):
    """Expired preparation never changes sibling catalogue rows or XMLA faults.

    Covers Bug-19213, Bug-19266, Bug-16932, Bug-16940, Bug-16941, Bug-16947, Bug-16948 and Bug-16953.
    """
    import sys
    import time

    from anyio.to_process import current_default_process_limiter
    from starlette.requests import Request
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        Dimension, HierarchyDefinition, HierarchyLevel, Measure, Model, ModelColumn, ModelVersion,
        NamedSet, Persona, RowSecurityRule,
    )
    from shared.middleware.internal_bypass import internal_request_headers
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.domains.governance_advanced import (
        CertifyRequest, DeprecateRequest, NamedSetCreate, NamedSetRecovery, NamedSetUpdate, NamedSetValidateRequest,
    )
    from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER
    from shared.tests.named_set_boundary import (
        named_set_model,
        release_stalled_preparation,
        stall_named_set_preparation,
        unresponsive_named_set_preparation,
    )
    from src.api import named_set_worker, named_sets
    from src.auth.middleware import CurrentUser

    started = tmp_path / "started"
    started.mkdir()

    facts = [("NorthOnly", "North", 100), ("SouthOnly", "South", 1000)]
    async with named_set_model(aggregation="sum", facts=facts, schema=schema) as config:
        project_id, model_id = uuid.UUID(config["project_id"]), uuid.UUID(config["model_id"])
        technical_id, analyst_id = uuid.uuid4(), uuid.uuid4()
        market_hierarchy_id, restricted_hierarchy_id = uuid.uuid4(), uuid.uuid4()
        customer_id = uuid.UUID(config["dimensions"][0]["id"])
        date_id = uuid.uuid4()
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            customer = await db.get(Dimension, customer_id)
            source_column = await db.get(ModelColumn, customer.source_column_id)
            await db.execute(text("ALTER TABLE orders ADD COLUMN order_year text DEFAULT '2026'"))
            date_column = ModelColumn(id=uuid.uuid4(), model_table_id=source_column.model_table_id,
                                      column_name="order_year", data_type="text")
            db.add(date_column)
            await db.flush()
            db.add(Dimension(id=date_id, model_id=model_id, name="Date", source_column_id=date_column.id))
            region_id = uuid.UUID(config["dimensions"][1]["id"])
            region = await db.get(Dimension, region_id)
            (await db.get(ModelColumn, region.source_column_id)).is_hidden = True
            await db.execute(text("ALTER TABLE orders ADD COLUMN market_code text DEFAULT 'North'"))
            market_code = ModelColumn(
                id=uuid.uuid4(), model_table_id=source_column.model_table_id,
                column_name="market_code", data_type="text", is_hidden=True,
            )
            db.add(market_code)
            for hierarchy_id, name in ((market_hierarchy_id, "Markets"), (restricted_hierarchy_id, "RestrictedMarkets")):
                db.add(HierarchyDefinition(
                    id=hierarchy_id, model_id=model_id, name=name, type="explicit",
                    levels=[HierarchyLevel(
                        name="Market", ordinal=0, key_attribute_id=market_code.id,
                        key_attribute_source="physical_column",
                    )],
                ))
            db.add_all([
                Persona(id=technical_id, model_id=model_id, name="Refresh", slug="refresh",
                        audience_roles=["modeler"], bypass_row_security=True),
                Persona(id=analyst_id, model_id=model_id, name="Analyst", slug="analyst",
                        audience_roles=["analyst"], included_dimension_ids=[str(customer_id)],
                        included_hierarchy_ids=[str(market_hierarchy_id)]),
                RowSecurityRule(model_id=model_id, name="North customers", dimension_path="customer",
                                rule_type="role_predicate",
                                predicate_expression="in('customer', 'NorthOnly')",
                                applies_to_roles=["tenant_admin"], is_enabled=True),
            ])
            await db.commit()

        async def execute(_model, sql, _bearer, timeout_s=30.0, **scope):
            return await router(sql, model_id=str(model_id), **scope)

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        async def has_role(_db, user, _project_id, role, model_id=None):
            if role == "admin":
                return user in (modeler, other_admin)
            return user.role == "modeler"

        monkeypatch.setattr(named_sets, "get_tenant_db", tenant_db)
        monkeypatch.setattr(named_sets, "caller_has_role", has_role)
        monkeypatch.setattr(named_sets, "_execute_via_router", execute)
        modeler = CurrentUser(user_id="modeler", tenant_id="isolated", role="modeler",
                              email="refresher@example.test", raw_token="modeler")
        other_admin = CurrentUser(user_id="admin", tenant_id="isolated", role="modeler",
                                  email="admin@example.test", raw_token="admin")
        viewer = CurrentUser(user_id="viewer", tenant_id="isolated", role="viewer",
                             email="viewer@example.test", roles=["analyst"], raw_token="viewer")
        unassigned = CurrentUser(user_id="default", tenant_id="isolated", role="viewer",
                                 email="default@example.test", raw_token="default")
        request = Request({"type": "http", "headers": []})
        created = await named_sets.create_named_set(
            project_id, model_id,
            NamedSetCreate(name="TopCustomers", list_type="sql_fixed", builder_definition={
                "type": "topN", "entity": "customer", "measure": "value", "count": 1,
                "data_type": "string",
            }), modeler,
        )
        excel_set = await named_sets.create_named_set(
            project_id, model_id,
            NamedSetCreate(name="TopCustomerSet", list_type="dynamic_top_n", builder_definition={
                "type": "topN", "entity": "customer", "measure": "value", "count": 1,
            }), modeler,
        )
        refreshed = await named_sets.refresh_named_list(project_id, model_id, created.id, request, modeler)
        assert refreshed.builder_definition["members"] == ["SouthOnly"]

        scoped_modeler = CurrentUser(user_id="analyst-modeler", tenant_id="isolated", role="modeler",
                                     email="analyst-modeler@example.test", roles=["analyst"], raw_token="analyst-modeler")
        draft_preview = await named_sets.preview_named_set(
            project_id, model_id, created.id, request, persona_id=None,
            deployed_only=False, current_user=modeler, full_members=True,
        )
        assert [item["key"] for item in draft_preview.items] == ["SouthOnly"]
        assert draft_preview.total_count == 1 and not draft_preview.warnings
        with pytest.raises(HTTPException) as unpublished:
            await named_sets.preview_named_set(
                project_id, model_id, created.id, request, persona_id=analyst_id,
                deployed_only=False, current_user=scoped_modeler,
            )
        assert unpublished.value.status_code == 404

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            top = await db.get(NamedSet, created.id)
            top.certification_status = "certified"
            (await db.get(NamedSet, excel_set.id)).certification_status = "certified"
            recertified = NamedSet(
                model_id=model_id, name="RetiredCustomers", list_type="advanced_mdx",
                expression="{[customer].[customer].&[NorthOnly]}", certification_status="deprecated",
            )
            hidden = NamedSet(
                model_id=model_id, name="HiddenRegion", list_type="advanced_mdx",
                expression="{[region].[region].&[South]}", certification_status="certified",
            )
            slow_hidden = NamedSet(
                model_id=model_id, name="AardvarkHiddenRegion", list_type="advanced_mdx",
                expression=hidden.expression, certification_status="certified",
            )
            draft_conflict = NamedSet(
                model_id=model_id, name="Mismatched", list_type="fixed",
                expression="{[region].[region].&[South]}", certification_status="certified",
                builder_definition={"type": "fixedMembers", "dimension": "customer", "members": ["NorthOnly"]},
            )
            allowed_child = NamedSet(
                model_id=model_id, name="AllowedChild", list_type="advanced_mdx",
                expression="{[customer].[customer].&[NorthOnly]}", certification_status="certified",
            )
            aliases = [
                NamedSet(model_id=model_id, name=name, expression=expression,
                         list_type="advanced_mdx", certification_status="certified")
                for name, expression in [
                    ("AllowedParent", "AllowedChild"),
                    ("AllowedGrandparent", "[AllowedParent]"),
                    ("DateFilteredCustomers", "NonEmpty([AllowedChild], [Date].[Date].&[2026])"),
                    ("RestrictedParent", "Union([AllowedChild], [HiddenRegion])"),
                    ("MismatchedParent", "[Mismatched]"),
                ]
            ]
            reporting_sets = [
                NamedSet(model_id=model_id, name=f"ReportSet{index:02}", expression=allowed_child.expression,
                         list_type="advanced_mdx", certification_status="certified")
                for index in range(1, 13)
            ]
            # A database case-insensitive name can still share another set's
            # Python casefold. Each row needs its own bind verdict.
            same_folded_name = [
                NamedSet(model_id=model_id, name=name, list_type="advanced_mdx",
                         expression=expression, certification_status="certified")
                for name, expression in [
                    ("Straße", allowed_child.expression), ("STRASSE", hidden.expression),
                ]
            ]
            db.add_all([hidden, slow_hidden, draft_conflict, allowed_child, recertified,
                        *aliases, *same_folded_name, *reporting_sets])
            await db.flush()
            await named_sets._create_version(db, hidden, modeler.email, "Created")
            hidden_id = hidden.id
            recertified_id = recertified.id
            published = ModelVersion(
                model_id=model_id, version_number=2, created_by=modeler.email,
                snapshot_json=await snapshot_model(model_id, db),
            )
            await _persist_model_save(db, published)
            (await db.get(Model, model_id)).deployed_version_id = published.id
            await db.commit()

        for definition, valid, compiled in [
            ({"builder_definition": {"type": "fixedMembers", "dimension": "customer",
                                     "members": ["NorthOnly"]}}, True, True),
            ({"list_type": "dynamic_top_n", "builder_definition": {"type": "topN", "entity": "customer",
                                     "measure": "value", "count": 1, "data_type": "string"}}, True, True),
            ({"list_type": "sql_fixed", "builder_definition": {"type": "sql_query",
                                     "query": "SELECT customer FROM sales", "data_type": "string"}}, True, False),
            ({"expression": "{[customer].[customer].&[NorthOnly]} /* [region] [missing] */"}, True, False),
            ({"list_type": "fixed", "expression": "{[customer].[customer].&[NorthOnly]}"}, True, False),
            ({"expression": "AllowedGrandparent"}, True, False),
            ({"expression": "[AllowedGrandparent]"}, True, False),
            ({"expression": "Union({[customer].[customer].&[NorthOnly]}, HiddenRegion)"}, False, False),
            ({"expression": "Union({[customer].[customer].&[NorthOnly]}, MissingSet)"}, False, False),
            ({"expression": "{[region].[region].&[South]}"}, False, False),
            ({"expression": "[Markets].[Markets].[Market].Members"}, True, False),
            ({"expression": "[Markets].[Markets].[Absent].Members"}, False, False),
            ({"expression": "[RestrictedMarkets].[RestrictedMarkets].[Market].Members"}, False, False),
            ({"builder_definition": {"type": "topN", "entity": "region",
                                     "measure": "value", "count": 1}}, False, False),
            ({"builder_definition": {"type": "topN", "entity": "missing",
                                     "measure": "value", "count": 1}}, False, False),
            ({"list_type": "sql_fixed", "builder_definition": {"type": "sql_query",
                                     "query": "SELECT region FROM sales", "data_type": "string"}}, False, False),
        ]:
            verdict = await named_sets.validate_named_set(
                project_id, model_id, NamedSetValidateRequest(**definition), scoped_modeler,
                query_scope={"_field_surface": {"persona_id": str(analyst_id), "deployed_version_id": str(published.id)}},
            )
            assert verdict.is_valid is valid, (definition, verdict)
            assert bool(verdict.compiled_expression) is compiled
            if not valid:
                assert verdict.errors == ["Definition unavailable in current governed scope"]
            elif "expression" in definition:
                assert not verdict.warnings

        conflicting = await named_sets.validate_named_set(
            project_id, model_id, NamedSetValidateRequest(
                builder_definition={"type": "fixedMembers", "dimension": "customer", "members": ["NorthOnly"]},
                expression="{[region].[region].&[South]}",
            ), scoped_modeler, query_scope={"_field_surface": {"persona_id": str(analyst_id), "deployed_version_id": str(published.id)}},
        )
        assert not conflicting.is_valid

        withdrawal = NamedSetUpdate(certification_status="draft")
        with pytest.raises(HTTPException) as denied:
            await named_sets.update_named_set(project_id, model_id, allowed_child.id, withdrawal, scoped_modeler)
        assert denied.value.status_code == 403

        for set_id in (created.id, allowed_child.id):
            edited = await named_sets.update_named_set(
                project_id, model_id, set_id,
                NamedSetUpdate(description="Unpublished edit", certification_status="draft"), modeler,
            )
            assert edited.certification_status == "draft"

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            customer = await db.get(Dimension, uuid.UUID(config["dimensions"][0]["id"]))
            value = await db.get(Measure, uuid.UUID(config["measures"][0]["id"]))
            customer.name = "draft_customer"
            value.name = "draft_value"
            (await db.get(NamedSet, allowed_child.id)).name = "DraftChild"
            await db.commit()

        # The modeller queries with an assigned persona, yet Model Builder
        # history and detail read the draft, which no longer binds against
        # the deployed model, on the modeller's own authorization.
        async with factory() as db:
            modeller_persona = await named_sets.resolve_effective_persona(
                db, current_user=modeler, model_id=model_id, requested_persona_id=None,
            )
        assert modeller_persona.id == technical_id
        history =await named_sets.list_named_set_versions(
            project_id, model_id, created.id, current_user=modeler,
        )
        assert [row.version_number for row in history] == [3, 2, 1]
        assert history[0].snapshot["description"] == "Unpublished edit"
        assert history[0].changed_by == modeler.email
        draft_detail = await named_sets.get_named_set(
            project_id, model_id, created.id, request, persona_id=None, current_user=modeler,
        )
        assert draft_detail.description == "Unpublished edit"

        deployed_preview =await named_sets.preview_named_set_by_definition(
            project_id, model_id, NamedSetValidateRequest(builder_definition={
                "type": "topN", "entity": "customer", "measure": "value", "count": 1,
            }), request, persona_id=None, current_user=viewer,
        )
        assert [item["key"] for item in deployed_preview.items] == ["NorthOnly"]
        assert not deployed_preview.warnings
        assert router.calls[-1]["expected_deployed_version_id"] == str(published.id)

        async def preview_definition(**definition):
            return await named_sets.preview_named_set_by_definition(
                project_id, model_id, NamedSetValidateRequest(**definition), request,
                persona_id=None, current_user=viewer,
            )

        # The same builder uses SQL or MDX semantics according to its kind.
        # A hierarchy name from a previous edit is immaterial to a SQL list.
        for definition_type, builder in (
            ("fixedMembers", lambda name: {
                "dimension": name, "members": [{"key": "NorthOnly", "caption": "North"}],
                "hierarchy": "UnavailableHierarchy",
            }),
            ("topN", lambda name: {"entity": name, "measure": "value", "count": 1}),
            ("filter", lambda name: {"entity": name, "conditions": [
                {"field": "value", "operator": ">", "value": 0},
            ]}),
            ("sql_query", lambda name: {"query": f"SELECT {name} FROM sales"}),
        ):
            outcomes = []
            for name in ("customer", "region", "missing"):
                body = {
                    "list_type": "sql_fixed",
                    "builder_definition": {"type": definition_type, "data_type": "string", **builder(name)},
                }
                verdict = await named_sets.validate_named_set(
                    project_id, model_id, NamedSetValidateRequest(**body), viewer,
                )
                preview = await preview_definition(**body)
                outcomes.append((verdict, preview))
            verdict, preview = outcomes[0]
            assert verdict.is_valid and verdict.compiled_expression is None, (definition_type, verdict)
            assert [item["key"] for item in preview.items] == ["NorthOnly"], (definition_type, preview)
            assert not preview.warnings
            assert outcomes[1] == outcomes[2], definition_type
            refused, withheld = outcomes[1]
            assert not refused.is_valid and not withheld.items
            assert refused.errors == withheld.warnings == ["Definition unavailable in current governed scope"]

        raw_previews = [
            await preview_definition(expression=f"Union({{[customer].[customer].&[NorthOnly]}}, {name})")
            for name in ("AllowedParent", "[AllowedParent]", "HiddenRegion", "MissingSet")
        ]
        assert raw_previews[0] == raw_previews[1]
        assert "raw/advanced MDX" in raw_previews[0].warnings[0]
        assert raw_previews[2] == raw_previews[3]
        assert raw_previews[2].warnings == ["Definition unavailable in current governed scope"]

        fixed_previews = [
            await preview_definition(list_type="fixed", builder_definition={
                "type": "fixedMembers", "dimension": dimension, "hierarchy": hierarchy,
                "members": [member], "data_type": "string",
            })
            for dimension, hierarchy, member in (
                ("customer", "customer", "NorthOnly"),
                ("Markets", "Markets", "North"),
                ("customer", "RestrictedMarkets", "North"),
                ("customer", "AbsentMarkets", "North"),
            )
        ]
        assert [item["key"] for item in fixed_previews[0].items] == ["NorthOnly"]
        assert [item["key"] for item in fixed_previews[1].items] == ["North"]
        assert fixed_previews[2] == fixed_previews[3] == raw_previews[2]

        from fastapi import Response

        async def catalogue(caller, req=request, *, reference_name=None, deployed_only=True,
                            persona_id=None, query_scope=None):
            return await named_sets.list_named_sets(
                project_id, model_id, Response(), req, persona_id=persona_id, reference_name=reference_name,
                deployed_only=deployed_only, current_user=caller,
                query_scope=query_scope,
            )

        for scope in (
            {"persona_id": analyst_id},
            {"persona_id": None, "query_scope": {"_field_surface": {
                "persona_id": str(analyst_id), "deployed_version_id": str(published.id),
            }}},
        ):
            rows = {entry.name: entry for entry in await catalogue(
                scoped_modeler, deployed_only=False, **scope,
            )}
            assert "HiddenRegion" not in rows and "DraftChild" not in rows
            assert rows["AllowedChild"].description is None
            assert rows["AllowedParent"].expression == "AllowedChild"
            detail = await named_sets.get_named_set(
                project_id, model_id, allowed_child.id, request, current_user=scoped_modeler, **scope,
            )
            assert detail.description is None and detail.name == "AllowedChild"
            scoped_preview = await named_sets.preview_named_set(
                project_id, model_id, created.id, request,
                deployed_only=False, current_user=scoped_modeler, **scope,
            )
            assert [item["key"] for item in scoped_preview.items] == ["NorthOnly"]

        refusals = []
        for set_id in (hidden_id, uuid.uuid4()):
            with pytest.raises(HTTPException) as unavailable:
                await named_sets.preview_named_set(
                    project_id, model_id, set_id, request,
                    persona_id=None, deployed_only=False, current_user=viewer,
                )
            refusals.append((unavailable.value.status_code, unavailable.value.detail))
        assert refusals == [(404, "Named set not found")] * 2

        for caller in (unassigned, viewer):
            rows = {entry.name: entry for entry in await catalogue(caller)}
            expected_names = {"AllowedChild", "AllowedParent", "AllowedGrandparent", "RetiredCustomers",
                              "Straße", "TopCustomers", "TopCustomerSet"}
            expected_names.update(row.name for row in reporting_sets)
            if caller is unassigned:
                expected_names.add("DateFilteredCustomers")
            assert set(rows) == expected_names
            assert rows["AllowedGrandparent"].expression == "[AllowedParent]"
            entry = rows["TopCustomers"]
            assert entry.name == "TopCustomers" and entry.description is None
            assert entry.certification_status == rows["AllowedChild"].certification_status == "certified"
            nested = await named_sets.get_named_set(
                project_id, model_id, rows["AllowedGrandparent"].id, request,
                persona_id=None, current_user=caller,
            )
            assert nested.expression == "[AllowedParent]"
            detail = await named_sets.get_named_set(
                project_id, model_id, created.id, request, persona_id=None, current_user=caller,
            )
            (version,) = await named_sets.list_named_set_versions(
                project_id, model_id, created.id, current_user=caller,
            )
            assert version.version_number == 2 and version.snapshot["description"] is None
            assert version.changed_by is None
            for definition in (entry.builder_definition, detail.builder_definition,
                               version.snapshot["builder_definition"]):
                assert {"members", "refresh_context", "saved_query"}.isdisjoint(definition)
            with pytest.raises(HTTPException) as not_visible:
                await named_sets.list_named_set_versions(project_id, model_id, hidden_id, current_user=caller)
            assert not_visible.value.status_code == 404

        internal = Request({"type": "http", "headers": [
            (key.lower().encode(), value.encode()) for key, value in internal_request_headers().items()
        ]})
        discovery = await catalogue(unassigned, internal)
        execute_rows = await catalogue(
            viewer, internal, persona_id=analyst_id,
            reference_name=["AllowedGrandparent", "DateFilteredCustomers"],
        )
        from defusedxml import ElementTree as ET

        xmla_config = {
            **config,
            "dimensions": config["dimensions"][:1],
            "persona": {"id": str(analyst_id), "slug": "analyst", "includes_hidden_columns": False},
        }
        discover_body = await xmla({
            **config, "dimensions": [config["dimensions"][0],
                                     {"id": str(date_id), "name": "Date", "data_type": "text"}],
            "sets": [row.model_dump(mode="json") for row in discovery],
            "discover_sets": True,
        })
        rowset = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
        set_rows = {row.findtext(f"{rowset}SET_NAME"): row
                    for row in ET.fromstring(discover_body).iter(f"{rowset}row")}
        assert set_rows["AllowedGrandparent"].findtext(f"{rowset}DIMENSIONS") == "[Dimensions].[customer]"
        assert set_rows["AllowedGrandparent"].findtext(f"{rowset}EXPRESSION") == "[AllowedParent]"
        assert set_rows["DateFilteredCustomers"].findtext(f"{rowset}DIMENSIONS") == "[Dimensions].[customer]"
        assert {row.name for row in execute_rows} == {"AllowedChild", "AllowedParent", "AllowedGrandparent"}
        assert "RestrictedParent" not in set_rows
        assert "MismatchedParent" not in set_rows

        axis_body = await xmla({
            **xmla_config, "sets": [row.model_dump(mode="json") for row in execute_rows],
            "statement": "SELECT {[Measures].[value]} ON 0, [AllowedGrandparent] ON 1 FROM [sales]",
        })
        dataset = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        axis = ET.fromstring(axis_body).findall(f".//{dataset}Axis[@name='Axis1']//{dataset}Caption")
        assert [element.text for element in axis] == ["NorthOnly"], axis_body

        mixed_statement = (
            "SELECT {[Measures].[value]} ON 0, "
            "Union([AllowedGrandparent], [AardvarkHiddenRegion]) ON 1 FROM [sales]"
        )
        mixed_references = [slow_hidden.name, "AllowedGrandparent"]

        surface = await named_sets.bound_field_surface(
            str(model_id), viewer, persona_id=str(analyst_id),
            expected_deployed_version_id=str(published.id),
        )
        scoped = {"_field_surface": surface, "fact_group_id": surface["fact_group_id"]}

        # Exercise worker faults with the router's deployed persona proof.
        # Keep the independent, unscoped lookup after deletion as the oracle.
        async def bounded_catalogue(references, *, budget, query_scope=scoped):
            headers = {**internal_request_headers(), NAMED_SET_DEADLINE_HEADER: str(time.time() + budget)}
            bounded_request = Request({"type": "http", "headers": [
                (key.lower().encode(), value.encode()) for key, value in headers.items()
            ]})
            async with asyncio.timeout(budget):
                rows = await catalogue(viewer, bounded_request, persona_id=analyst_id,
                                       reference_name=references, query_scope=query_scope)
            return [row.model_dump(mode="json") for row in rows]

        async def saturated_catalogues():
            # Two identical budgets put the end of the first name's proof
            # almost exactly at the second request's first admission deadline.
            # Queue the sibling after admission, with room for a full cold
            # launch once the first request releases the only process slot.
            admitted = asyncio.Event()
            start = named_sets.start_preparation_worker

            async def signal_admission(end, *, launch_limit):
                worker = await start(end, launch_limit=launch_limit)
                admitted.set()
                return worker

            with monkeypatch.context() as patch:
                patch.setattr(named_sets, "start_preparation_worker", signal_admission)
                async with asyncio.TaskGroup() as tasks:
                    first = tasks.create_task(bounded_catalogue(mixed_references, budget=12))
                    await asyncio.wait_for(admitted.wait(), timeout=12)
                    assert limiter.borrowed_tokens == 1
                    second = tasks.create_task(bounded_catalogue(mixed_references, budget=24))
            return [first.result(), second.result()]

        def honour_requested_budget(fault):
            # Model Service caps a lookup at the router client timeout (15 s by
            # default). The queued request has a 24 s budget, so
            # the cap must let that budget reach the binding.
            read_setting = named_sets.system_snapshot_get
            fault.setattr(named_sets, "system_snapshot_get", lambda key: (
                30 if key == "gateway.router_client_timeout_default" else read_setting(key)
            ))

        # Open the catalogue and deployment-check connections before occupying
        # the workers, so this test measures preparation instead of DNS.
        async with factory() as first, factory() as second, factory() as third, factory() as fourth:
            await asyncio.gather(*(db.connection() for db in (first, second, third, fourth)))

        # CI disables bytecode writes in the checkout. Let fresh children reuse
        # compiled imports within this scenario, including during replacement.
        # Keep the stalled-worker markers separate from the import cache.
        monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path / "bytecode"))
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
        start_worker = named_set_worker._start_worker
        stalled_processes = []

        async def stall_startup(processes=stalled_processes):
            # This child must block before readiness, without importing site
            # packages or competing with real workers for the bytecode cache.
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read(1)",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            processes.append(process)
            return process

        with monkeypatch.context() as fault:
            fault.setattr(current_default_process_limiter(), "total_tokens", 2)
            fault.setattr(named_set_worker, "_start_worker", stall_startup)
            startup_failures = await asyncio.gather(
                bounded_catalogue([hidden.name], budget=4),
                bounded_catalogue([slow_hidden.name], budget=4),
                return_exceptions=True,
            )
        assert all(isinstance(exc, HTTPException) for exc in startup_failures), startup_failures
        assert [
            (exc.status_code, exc.detail) for exc in startup_failures
        ] == [(503, "Governed compatibility unavailable")] * 2
        await named_set_worker.drain_preparation_workers()
        assert current_default_process_limiter().borrowed_tokens == 0
        assert len(stalled_processes) == 2
        assert all(process.returncode is not None and process.returncode < 0 for process in stalled_processes)
        for process in stalled_processes:
            with pytest.raises(ProcessLookupError):
                os.kill(process.pid, 0)

        recovered_processes = []

        async def track_cold_start():
            if recovered_processes and current_default_process_limiter().total_tokens == 1:
                # Even a replacement must wait for the previous child to exit.
                assert recovered_processes[-1].returncode is not None
            process = await start_worker()
            recovered_processes.append(process)
            return process

        reporting_names = [row.name for row in reporting_sets]
        with monkeypatch.context() as fault:
            fault.setattr(named_set_worker, "_start_worker", track_cold_start)
            reporting_rows = await catalogue(viewer, internal, persona_id=analyst_id, reference_name=reporting_names)
        await named_set_worker.drain_preparation_workers()
        assert {row.name for row in reporting_rows} == set(reporting_names)
        (reporting_worker,) = recovered_processes
        assert reporting_worker.returncode is not None
        recovered_processes.clear()
        reporting_axis = f"[{reporting_names[0]}]"
        for name in reporting_names[1:]:
            reporting_axis = f"Union({reporting_axis}, [{name}])"
        reporting_body = await xmla({
            **xmla_config, "sets": [row.model_dump(mode="json") for row in reporting_rows],
            "statement": f"SELECT {{[Measures].[value]}} ON 0, {reporting_axis} ON 1 FROM [sales]",
        })
        axis = ET.fromstring(reporting_body).findall(f".//{dataset}Axis[@name='Axis1']//{dataset}Caption")
        assert [element.text for element in axis] == ["NorthOnly"], reporting_body

        # A multi-reference launch gets at most a quarter of the request.
        # Use the saturated budget when a real child must start after a
        # timeout or alongside another child on a busy runner.
        recovery_budget = 24

        async def stall_preceding_startup():
            if len(stalled_processes) == 2:
                return await stall_startup()
            return await track_cold_start()

        with monkeypatch.context() as fault:
            fault.setattr(current_default_process_limiter(), "total_tokens", 1)
            honour_requested_budget(fault)
            fault.setattr(named_set_worker, "_start_worker", stall_preceding_startup)
            startup_rows = await bounded_catalogue(mixed_references, budget=recovery_budget)
        await named_set_worker.drain_preparation_workers()
        assert len(stalled_processes) == 3
        assert stalled_processes[-1].returncode < 0
        with pytest.raises(ProcessLookupError):
            os.kill(stalled_processes[-1].pid, 0)
        assert len(recovered_processes) == 1
        assert recovered_processes.pop().returncode is not None

        release_handle = asyncio.Event()
        delayed_processes = []

        async def delay_first_handle():
            if delayed_processes:
                return await track_cold_start()
            process = await start_worker()
            delayed_processes.append(process)
            await release_handle.wait()
            return process

        limiter = current_default_process_limiter()
        with monkeypatch.context() as fault:
            honour_requested_budget(fault)
            fault.setattr(limiter, "total_tokens", 2)
            fault.setattr(named_set_worker, "_start_worker", delay_first_handle)
            lookup = asyncio.create_task(bounded_catalogue(mixed_references, budget=recovery_budget))
            try:
                done, _ = await asyncio.wait({lookup}, timeout=recovery_budget)
                assert lookup in done, "A pending process handle held up the catalogue reply"
                delayed_rows = lookup.result()
                (delayed_process,) = delayed_processes
                assert delayed_process.returncode is None and limiter.borrowed_tokens >= 1
            finally:
                release_handle.set()
                await asyncio.gather(lookup, return_exceptions=True)
                await named_set_worker.drain_preparation_workers()
            assert limiter.borrowed_tokens == 0
        with pytest.raises(ProcessLookupError):
            os.kill(delayed_process.pid, 0)
        (replacement,) = recovered_processes
        assert replacement.returncode is not None
        recovered_processes.clear()

        release_stalled_preparation.clear()
        with ThreadPoolExecutor(max_workers=2) as executor, monkeypatch.context() as fault:
            honour_requested_budget(fault)
            fault.setattr(asyncio.get_running_loop(), "_default_executor", executor)
            fault.setattr(current_default_process_limiter(), "total_tokens", 2)
            fault.setattr(named_sets, "expand_named_set_expression", partial(
                stall_named_set_preparation, named_sets.expand_named_set_expression, started, hidden.name,
            ))
            fault.setattr(named_sets, "prepare_named_set_probe", partial(
                stall_named_set_preparation, named_sets.prepare_named_set_probe, started, slow_hidden.name,
            ))
            try:
                # Both real workers must start and reach the preparation
                # stalls. The shorter refusal case above stalls startup itself.
                assert await asyncio.gather(
                    bounded_catalogue([hidden.name], budget=12, query_scope=scoped),
                    bounded_catalogue([slow_hidden.name], budget=12, query_scope=scoped),
                ) == [[], []]
                await named_set_worker.drain_preparation_workers()
                assert len(list(started.iterdir())) == 2
                fault.setattr(current_default_process_limiter(), "total_tokens", 1)
                fault.setattr(named_set_worker, "_start_worker", track_cold_start)
                withheld_rows = await bounded_catalogue(mixed_references, budget=recovery_budget)
                await named_set_worker.drain_preparation_workers()
                # The stalled preparation ended inside the worker, which then
                # prepared the permitted set without another process slot.
                (survivor,) = recovered_processes
                assert survivor.returncode is not None
                recovered_processes.clear()
                # With one slot, a second request waits for admission instead
                # of taking capacity an admitted request needs for later names.
                concurrent_rows = await saturated_catalogues()
                await named_set_worker.drain_preparation_workers()
                assert limiter.borrowed_tokens == 0
                assert len(recovered_processes) == 2
                assert all(process.returncode is not None for process in recovered_processes)
                recovered_processes.clear()
            finally:
                release_stalled_preparation.set()
        with monkeypatch.context() as fault:
            honour_requested_budget(fault)
            fault.setattr(limiter, "total_tokens", 1)
            fault.setattr(named_set_worker, "_start_worker", track_cold_start)
            fault.setattr(named_sets, "prepare_named_set_probe", partial(
                unresponsive_named_set_preparation, named_sets.prepare_named_set_probe, slow_hidden.name,
            ))
            # Post-admission unresponsive reply expires settlement, kills and
            # reaps the stuck child under the held token, and starts a
            # replacement child for the independent permitted set.
            replaced_rows = await bounded_catalogue(mixed_references, budget=recovery_budget)
            await named_set_worker.drain_preparation_workers()
            assert limiter.borrowed_tokens == 0
            assert len(recovered_processes) == 2
            assert recovered_processes[0].returncode is not None and recovered_processes[0].returncode < 0
            assert recovered_processes[1].returncode is not None
            for process in recovered_processes:
                with pytest.raises(ProcessLookupError):
                    os.kill(process.pid, 0)
            recovered_processes.clear()

            # Under saturated single-slot capacity, concurrent requests each
            # recover their unresponsive worker without starving the sibling.
            concurrent_replaced_rows = await saturated_catalogues()
            await named_set_worker.drain_preparation_workers()
            assert limiter.borrowed_tokens == 0
            assert len(recovered_processes) == 4
            assert sum(1 for process in recovered_processes if process.returncode is not None and process.returncode < 0) >= 2
            assert all(process.returncode is not None for process in recovered_processes)
            for process in recovered_processes:
                with pytest.raises(ProcessLookupError):
                    os.kill(process.pid, 0)
            recovered_processes.clear()

            # Initial admission succeeds, post-admission reply ignores the
            # timer, and replacement startup stalls: must fail closed with
            # HTTP 503 rather than returning a partial HTTP 200 catalogue.
            replacement_stalled = []

            async def stall_replacement_start():
                if not recovered_processes:
                    return await track_cold_start()
                return await stall_startup(replacement_stalled)

            fault.setattr(named_set_worker, "_start_worker", stall_replacement_start)
            with pytest.raises(HTTPException) as replacement_failed:
                await bounded_catalogue(mixed_references, budget=recovery_budget)
            assert (replacement_failed.value.status_code, replacement_failed.value.detail) == (
                503, "Governed compatibility unavailable",
            )
            await named_set_worker.drain_preparation_workers()
            assert limiter.borrowed_tokens == 0
            assert len(recovered_processes) == 1 and len(replacement_stalled) == 1
            for process in (*recovered_processes, *replacement_stalled):
                assert process.returncode is not None and process.returncode < 0
                with pytest.raises(ProcessLookupError):
                    os.kill(process.pid, 0)
            recovered_processes.clear()

        async def lookup_with_single_held_slot():
            # The only process slot stays with a launch whose handle has not
            # arrived; admission fails closed the same way whatever names follow.
            release = asyncio.Event()
            held = []

            async def hold_handle():
                process = await start_worker()
                held.append(process)
                await release.wait()
                return process

            with monkeypatch.context() as fault:
                fault.setattr(limiter, "total_tokens", 1)
                fault.setattr(named_set_worker, "_start_worker", hold_handle)
                lookup = asyncio.create_task(bounded_catalogue(mixed_references, budget=12))
                try:
                    done, _ = await asyncio.wait({lookup}, timeout=12)
                    assert lookup in done, "A pending process handle held up the catalogue reply"
                    exc = lookup.exception()
                    assert isinstance(exc, HTTPException)
                    failure = (exc.status_code, exc.detail)
                    assert failure == (503, "Governed compatibility unavailable")
                    assert held[0].returncode is None and limiter.borrowed_tokens == 1
                finally:
                    release.set()
                    await asyncio.gather(lookup, return_exceptions=True)
                    await named_set_worker.drain_preparation_workers()
                assert limiter.borrowed_tokens == 0
            assert len(held) == 1
            with pytest.raises(ProcessLookupError):
                os.kill(held[0].pid, 0)
            return failure

        held_slot_failure = await lookup_with_single_held_slot()
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            await db.delete(await db.get(NamedSet, slow_hidden.id))
            await db.commit()
        with monkeypatch.context() as fault:
            honour_requested_budget(fault)
            absent_rows = await bounded_catalogue(mixed_references, budget=recovery_budget, query_scope=None)
        assert {row["name"] for row in absent_rows} == {"AllowedChild", "AllowedParent", "AllowedGrandparent"}
        assert startup_rows == delayed_rows == withheld_rows == replaced_rows == absent_rows
        assert concurrent_rows == concurrent_replaced_rows == [absent_rows, absent_rows]
        assert held_slot_failure == await lookup_with_single_held_slot()
        faults = [
            await xmla({**xmla_config, "sets": rows, "statement": mixed_statement})
            for rows in (
                startup_rows, delayed_rows, withheld_rows, replaced_rows,
                *concurrent_rows, *concurrent_replaced_rows, absent_rows,
            )
        ]
        assert all(fault == faults[0] for fault in faults)
        assert "Fault" in faults[0] and slow_hidden.name.lower() in faults[0].lower()

        withheld_names = ("HiddenRegion", "RestrictedParent", "Mismatched", "MismatchedParent", "STRASSE")
        rows = await catalogue(
            unassigned, internal, reference_name=["TopCustomerSet", "TopCustomers", *withheld_names],
        )
        (allowed,) = rows
        assert allowed.name == "TopCustomerSet" and allowed.builder_definition["saved_query"]
        assert "members" not in allowed.builder_definition

        preview = await named_sets.preview_named_set(
            project_id, model_id, created.id, request,
            persona_id=None, deployed_only=True, current_user=viewer,
        )
        assert [item["key"] for item in preview.items] == ["NorthOnly"]
        assert not preview.warnings

        async def read_recertified():
            return await read_consumer_set(recertified_id)

        async def read_consumer_set(set_id):
            return next(row for row in await catalogue(viewer) if row.id == set_id)

        async def update_set(set_id, **updates):
            return await named_sets.update_named_set(
                project_id, model_id, set_id, NamedSetUpdate(**updates), modeler,
            )

        async def delete_for_undo(set_id):
            response = await named_sets.delete_named_set(
                project_id, model_id, set_id, modeler, recoverable=True,
            )
            return NamedSetRecovery.model_validate_json(response.body)

        echoed = await named_sets.update_named_set(
            project_id, model_id, allowed_child.id,
            NamedSetUpdate(name="AllowedChild", description="Another draft edit", certification_status="draft"),
            modeler,
        )
        assert echoed.certification_status == "draft"
        with pytest.raises(HTTPException) as denied:
            await named_sets.update_named_set(project_id, model_id, allowed_child.id, withdrawal, scoped_modeler)
        assert denied.value.status_code == 403
        assert next(row for row in await catalogue(viewer) if row.id == allowed_child.id).certification_status == "certified"
        promotion = await update_set(allowed_child.id, certification_status="shared")
        history = promotion.certification_change
        served = await read_consumer_set(allowed_child.id)
        assert (promotion.certification_status, served.certification_status) == ("shared", "shared")
        with pytest.raises(HTTPException) as denied:
            await named_sets.update_named_set(
                project_id, model_id, allowed_child.id,
                NamedSetUpdate(certification_replay=history.before), scoped_modeler,
            )
        assert denied.value.status_code == 403
        for state, expected_draft, expected_publication in (
            (history.before, "draft", "certified"),
            (history.after, "shared", "shared"),
            (history.before, "draft", "certified"),
        ):
            draft = await update_set(allowed_child.id, certification_replay=state)
            served = await read_consumer_set(allowed_child.id)
            assert (draft.certification_status, draft.description) == (expected_draft, echoed.description)
            assert (served.certification_status, served.description) == (expected_publication, None)

        promotion = await update_set(allowed_child.id, certification_status="certified")
        for state, expected_draft in (
            (promotion.certification_change.before, "draft"),
            (promotion.certification_change.after, "certified"),
            (promotion.certification_change.before, "draft"),
        ):
            draft = await update_set(allowed_child.id, certification_replay=state)
            assert draft.certification_status == expected_draft
            assert (await read_consumer_set(allowed_child.id)).certification_status == "certified"

        await named_sets.update_named_set(
            project_id, model_id, allowed_child.id,
            NamedSetUpdate(description="Independent draft edit"), scoped_modeler,
        )
        with pytest.raises(HTTPException, match="Named set definition changed") as stale:
            await update_set(allowed_child.id, certification_replay=promotion.certification_change.after)
        assert stale.value.status_code == 409
        async with factory() as db:
            draft = await db.get(NamedSet, allowed_child.id)
            assert (draft.description, draft.certification_status) == ("Independent draft edit", "draft")
        assert (await read_consumer_set(allowed_child.id)).certification_status == "certified"
        await update_set(allowed_child.id, description=echoed.description)

        withdrawal_conflict = (await update_set(allowed_child.id, certification_status="shared")).certification_change
        withdrawn = await named_sets.update_named_set(
            project_id, model_id, allowed_child.id, withdrawal, other_admin,
        )
        with pytest.raises(HTTPException) as stale:
            await update_set(allowed_child.id, certification_replay=withdrawal_conflict.before)
        assert stale.value.status_code == 409
        assert withdrawn.description == echoed.description
        assert withdrawn.expression == echoed.expression
        assert all(row.id != allowed_child.id for row in await catalogue(viewer))
        recovery = await delete_for_undo(allowed_child.id)
        await named_sets.restore_deleted_named_set(project_id, model_id, recovery, modeler)
        assert all(row.id != allowed_child.id for row in await catalogue(viewer))

        assert (await read_recertified()).certification_status == "deprecated"
        # Restore the field names used by the definition before publishing it.
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            customer = await db.get(Dimension, customer_id)
            value = await db.get(Measure, uuid.UUID(config["measures"][0]["id"]))
            customer.name = "customer"
            value.name = "value"
            await db.commit()

        await named_sets.certify_named_set(project_id, model_id, recertified_id, CertifyRequest(), modeler)
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            (await db.get(Model, model_id)).deployed_version_id = published.id
            await db.commit()
        assert (await read_recertified()).certification_status == "certified"
        recertified_edit = await update_set(recertified_id, description="Recertified draft")
        assert recertified_edit.draft_certification_before == "certified"
        assert recertified_edit.certification_status == "draft"
        assert (await read_recertified()).certification_status == "certified"
        recertified_history = recertified_edit.definition_certification_change
        for description, state in ((None, recertified_history.before), (recertified_edit.description, recertified_history.after)):
            draft = await update_set(recertified_id, description=description, certification_replay=state)
            served = await read_recertified()
            assert (draft.description, draft.certification_status) == (description, state.draft_status)
            assert (served.description, served.certification_status) == (None, "certified")

        await named_sets.certify_named_set(project_id, model_id, recertified_id, CertifyRequest(), modeler)
        assert (await read_recertified()).certification_status == "certified"
        draft = await named_sets.update_named_set(
            project_id, model_id, recertified_id, NamedSetUpdate(description="Unpublished edit"), modeler,
        )
        assert draft.certification_status == "draft"
        served = await read_recertified()
        assert (served.certification_status, served.description) == ("certified", None)

        shared = await update_set(created.id, certification_status="shared")
        combined = await update_set(created.id, description="Combined edit", certification_status="certified")
        history = combined.certification_change
        definition_history = combined.definition_certification_change
        assert (combined.description, combined.certification_status) == ("Combined edit", "certified")
        with pytest.raises(HTTPException) as denied:
            await named_sets.update_named_set(
                project_id, model_id, created.id,
                NamedSetUpdate(description="Refused edit", certification_replay={"draft_status": "shared"}),
                scoped_modeler,
            )
        assert denied.value.status_code == 403
        for certification, definition, expected_description, expected_status in (
            (history.before, {}, "Combined edit", "shared"),
            (definition_history.before, {"description": shared.description}, shared.description, "shared"),
            (definition_history.after, {"description": "Combined edit"}, "Combined edit", "shared"),
            (history.after, {}, "Combined edit", "certified"),
            (history.before, {}, "Combined edit", "shared"),
            (definition_history.before, {"description": shared.description}, shared.description, "shared"),
        ):
            draft = await update_set(created.id, certification_replay=certification, **definition)
            served = await read_consumer_set(created.id)
            assert (draft.description, draft.certification_status) == (expected_description, expected_status)
            assert (served.description, served.certification_status) == (None, expected_status)

        # Definition history restores draft governance while consumer reads
        # continue to use the existing publication.
        before_edit = await update_set(created.id, description="Definition only")
        assert before_edit.certification_change is None
        assert (before_edit.draft_certification_before, before_edit.certification_status) == ("shared", "draft")
        definition_history = before_edit.definition_certification_change
        original_rule = {"type": "topN", "entity": "customer", "measure": "value", "count": 1, "data_type": "string"}
        changed_rule = {**original_rule, "count": 2}

        async def check_definition_conflict(description, current_description, replay):
            await named_sets.update_named_set(
                project_id, model_id, created.id, NamedSetUpdate(builder_definition=changed_rule), scoped_modeler,
            )
            with pytest.raises(HTTPException, match="Named set definition changed") as stale:
                await update_set(created.id, description=description, certification_replay=replay)
            assert stale.value.status_code == 409
            async with factory() as db:
                draft = await db.get(NamedSet, created.id)
                assert (draft.description, draft.certification_status, draft.builder_definition["count"]) == (
                    current_description, "draft", 2,
                )
            assert (await read_consumer_set(created.id)).certification_status == "shared"
            await update_set(created.id, builder_definition=original_rule)

        await check_definition_conflict(shared.description, before_edit.description, definition_history.before)
        with pytest.raises(HTTPException, match="Named set definition changed") as stale:
            await update_set(
                created.id, description=shared.description,
                certification_replay={"draft_status": definition_history.before.draft_status},
            )
        assert stale.value.status_code == 409
        for description, state in (
            (shared.description, definition_history.before),
            (before_edit.description, definition_history.after),
            (shared.description, definition_history.before),
        ):
            if state == definition_history.after:
                await check_definition_conflict(description, shared.description, state)
            draft = await update_set(created.id, description=description, certification_replay=state)
            served = await read_consumer_set(created.id)
            assert (draft.description, draft.certification_status) == (description, state.draft_status)
            assert (served.description, served.certification_status) == (None, "shared")

        # A newly saved definition incorporates the draft's own certification.
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            pending = NamedSet(
                model_id=model_id, name="AwaitingDeployment", list_type="advanced_mdx",
                expression=allowed_child.expression, certification_status="draft",
            )
            db.add(pending)
            await db.flush()
            pending_id = pending.id
            newly_saved = ModelVersion(
                model_id=model_id, version_number=8, created_by=modeler.email,
                snapshot_json=await snapshot_model(model_id, db),
            )
            db.add(newly_saved)
            await db.flush()
            await db.commit()

        promotion = await update_set(pending_id, certification_status="shared")
        undone = await update_set(pending_id, certification_replay=promotion.certification_change.before)
        assert undone.certification_status == "draft"

        # The Certified event predates the newer saved Draft definition.
        # Undo must restore the old publication across the save boundary.
        saved_draft_promotion = (await update_set(recertified_id, certification_status="shared")).certification_change
        for state, draft_status, published_status in (
            (saved_draft_promotion.before, "draft", "certified"),
            (saved_draft_promotion.after, "shared", "shared"),
            (saved_draft_promotion.before, "draft", "certified"),
        ):
            draft = await update_set(recertified_id, certification_replay=state)
            assert draft.certification_status == draft_status
            assert (await read_recertified()).certification_status == published_status

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            model.deployed_version_id = newly_saved.id
            await db.commit()
        assert {recertified_id, pending_id}.isdisjoint(row.id for row in await catalogue(viewer))
        served = await read_consumer_set(created.id)
        assert (served.description, served.certification_status) == (shared.description, "shared")
        with pytest.raises(HTTPException) as stale:
            await update_set(created.id, certification_replay=history.after)
        assert stale.value.status_code == 409
        assert (await read_consumer_set(created.id)).certification_status == "shared"
        recovery = await delete_for_undo(recertified_id)
        await named_sets.restore_deleted_named_set(project_id, model_id, recovery, modeler)
        assert all(row.id != recertified_id for row in await catalogue(viewer))
        # Restore the earlier deployed definition to exercise deprecation
        # against a set that was visible to the viewer.
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            (await db.get(Model, model_id)).deployed_version_id = published.id
            await db.commit()
        assert (await read_recertified()).certification_status == "certified"
        await update_set(recertified_id, certification_replay=saved_draft_promotion.after)
        assert (await read_recertified()).certification_status == "shared"
        await update_set(recertified_id, certification_replay=saved_draft_promotion.before)
        await named_sets.deprecate_named_set(
            project_id, model_id, recertified_id, DeprecateRequest(), other_admin,
        )
        for replay in (saved_draft_promotion.before, saved_draft_promotion.after):
            with pytest.raises(HTTPException) as stale:
                await update_set(recertified_id, certification_replay=replay)
            assert stale.value.status_code == 409
        await update_set(recertified_id, description=recertified_edit.description)
        with pytest.raises(HTTPException, match="Named set certification history changed") as stale:
            await update_set(recertified_id, description=None, certification_replay=recertified_history.before)
        assert stale.value.status_code == 409
        assert (await read_recertified()).certification_status == "deprecated"
        editor_row = next(row for row in await catalogue(modeler, deployed_only=False) if row.id == recertified_id)
        assert (editor_row.certification_status, editor_row.published_certification_status) == ("deprecated", "deprecated")
        await named_sets.certify_named_set(project_id, model_id, recertified_id, CertifyRequest(), modeler)
        assert (await read_recertified()).certification_status == "certified"

        for decision in ("draft", "deprecated"):
            for redo in (False, True):
                await update_set(recertified_id, description=None)
                await named_sets.certify_named_set(project_id, model_id, recertified_id, CertifyRequest(), modeler)
                edit = await update_set(recertified_id, description="Edited before governance change")
                replay = edit.definition_certification_change
                if redo:
                    await update_set(recertified_id, description=None, certification_replay=replay.before)
                if decision == "deprecated":
                    await named_sets.deprecate_named_set(
                        project_id, model_id, recertified_id, DeprecateRequest(), other_admin,
                    )
                else:
                    await named_sets.update_named_set(
                        project_id, model_id, recertified_id, NamedSetUpdate(certification_status=decision), other_admin,
                    )
                with pytest.raises(HTTPException, match="Named set certification history changed") as stale:
                    await update_set(
                        recertified_id, description=edit.description if redo else None,
                        certification_replay=replay.after if redo else replay.before,
                    )
                assert stale.value.status_code == 409
                editor_row = next(
                    row for row in await catalogue(modeler, deployed_only=False) if row.id == recertified_id
                )
                assert (editor_row.description, editor_row.certification_status) == (
                    None if redo else edit.description, decision,
                )

        # Exercise the model-service HTTP client against the real strict batch
        # binding path over a publication that contains these SQL lists.
        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            sql_lists = [
                NamedSet(model_id=model_id, name=name, list_type="sql_fixed", expression="",
                         certification_status="certified", builder_definition=definition)
                for name, definition in (
                    ("VisibleCustomers", {"type": "fixedMembers", "dimension": "customer",
                                          "members": ["NorthOnly"], "data_type": "string"}),
                    ("HiddenCustomers", {"type": "fixedMembers", "dimension": "region",
                                         "members": ["South"], "data_type": "string"}),
                    ("NestedCustomers", {"type": "sql_query", "data_type": "string",
                                         "saved_query": "SELECT customer FROM sales WHERE customer IN (@HiddenCustomers)"}),
                )
            ]
            db.add_all(sql_lists)
            await db.flush()
            last_version = await db.scalar(
                select(func.max(ModelVersion.version_number)).where(ModelVersion.model_id == model_id)
            )
            # This part exercises the SQL-list namespace through the router
            # subprocess. The MDX catalogue and its dependencies were exercised
            # separately above, through the model-service and XMLA paths.
            list_snapshot = await snapshot_model(model_id, db)
            list_snapshot["named_sets"] = [
                row for row in list_snapshot["named_sets"] if row.get("list_type") == "sql_fixed"
            ]
            list_version = ModelVersion(
                model_id=model_id, version_number=last_version + 1, created_by=modeler.email,
                snapshot_json=list_snapshot,
            )
            await _persist_model_save(db, list_version)
            (await db.get(Model, model_id)).deployed_version_id = list_version.id
            await db.commit()

        async def inspect_list(reference):
            definition = NamedSetValidateRequest(list_type="sql_fixed", builder_definition={
                "type": "sql_query", "data_type": "string",
                "query": f"SELECT customer FROM sales WHERE customer IN (@{reference})",
            })
            validation = await named_sets.validate_named_set(
                project_id, model_id, definition, viewer,
            )
            preview = await named_sets.preview_named_set_by_definition(
                project_id, model_id, definition, request, current_user=viewer, persona_id=None,
            )
            return validation, preview

        with monkeypatch.context() as boundary:
            boundary.setattr(named_set_visibility, "probe_binds", _REAL_PROBE_BINDS)
            boundary.setattr(named_set_visibility, "probe_binds_batch", _REAL_PROBE_BINDS_BATCH)
            validation, preview = await inspect_list("VisibleCustomers")
            assert validation.is_valid
            assert [item["key"] for item in preview.items] == ["NorthOnly"]
            missing = await inspect_list("MissingCustomers")
            assert missing[0].errors == ["Definition unavailable in current governed scope"]
            assert not missing[0].is_valid and not missing[1].items
            assert missing[1].warnings == missing[0].errors
            assert await inspect_list("HiddenCustomers") == missing
            assert await inspect_list("NestedCustomers") == missing


@pytest.mark.parametrize("rule", [
    {"type": "topN", "entity": "customer", "measure": "value", "count": 1},
    {"type": "filter", "entity": "customer", "conditions": [{"field": "value", "operator": ">", "value": 0}]},
    {"type": "sql_query", "query": "SELECT customer FROM sales"},
], ids=["top-n", "filter", "sql"])
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_delete_undo_restores_the_private_refresh_snapshot(tenant_schema_pool, rule):
    import json
    from shared.db.models import NamedSet
    from shared.schemas.pydantic_models import NamedSetRecovery
    from src.api import named_sets

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, set_id = await _seed_set(factory, "Customers")
        async with factory() as db:
            row = await db.get(NamedSet, set_id)
            row.builder_definition = {
                **rule, "data_type": "string", "members": ["NorthOnly"],
                "last_refreshed_at": "2026-01-01T00:00:00Z",
                "refresh_context": {"principal_id": _USER.email},
                "saved_query": "SELECT customer FROM sales",
            }
            await db.commit()
            original = row.builder_definition

        with _endpoint_db(factory):
            deletion = await named_sets.delete_named_set(
                project_id, model_id, set_id, _USER, recoverable=True,
            )
            recovery = NamedSetRecovery.model_validate(json.loads(deletion.body))
            async with factory() as db:
                assert await db.get(NamedSet, set_id) is None

            with pytest.raises(HTTPException) as denied:
                await named_sets.restore_deleted_named_set(
                    project_id, model_id, recovery, MagicMock(tenant_id="t", user_id="other"),
                )
            assert denied.value.status_code == 404

            restored = await named_sets.restore_deleted_named_set(project_id, model_id, recovery, _USER)
            assert restored.id == set_id
            assert {"members", "refresh_context"}.isdisjoint(restored.builder_definition)
            async with factory() as db:
                assert (await db.get(NamedSet, set_id)).builder_definition == original

            await named_sets.delete_named_set(project_id, model_id, set_id, _USER, recoverable=True)
            with pytest.raises(HTTPException) as consumed:
                await named_sets.restore_deleted_named_set(project_id, model_id, recovery, _USER)
            assert consumed.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_delete_undo_restores_related_records_and_expires_after_redo(tenant_schema_pool):
    """Bug-15386 and Bug-15967: Undo restores records and replacement links."""
    from sqlalchemy import update

    from shared.db.models import EntityTranslation, NamedSet, NamedSetDeletion, NamedSetUsage, NamedSetVersion, UserEntityPreference
    from shared.model_snapshot.serialiser import row_to_snapshot_dict
    from shared.schemas.pydantic_models import DeprecateRequest, NamedSetRecovery
    from src.api import named_sets

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, set_id = await _seed_set(factory, "Customers", versions=[{"description": "Original"}])
        previous_id, successor_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            db.add_all([
                NamedSet(id=ident, model_id=model_id, name=name, expression="{}")
                for ident, name in ((previous_id, "Previous"), (successor_id, "Successor"))
            ])
            db.add_all([
                NamedSetUsage(named_set_id=set_id, usage_type="cell", reported_by="reader@example.test"),
                EntityTranslation(
                    model_id=model_id, entity_id=set_id, entity_type="named_set",
                    locale="fr", field_name="display_name", translated_text="Clients",
                ),
                *[
                    UserEntityPreference(
                        model_id=model_id, entity_id=set_id, entity_type="named_set",
                        user_id=user_id, preference_type=kind,
                    )
                    for user_id, kind in (("first", "favourite"), ("second", "recently_used"))
                ],
            ])
            await db.commit()

        families = (
            (NamedSetVersion, NamedSetVersion.named_set_id),
            (NamedSetUsage, NamedSetUsage.named_set_id),
            (EntityTranslation, EntityTranslation.entity_id),
            (UserEntityPreference, UserEntityPreference.entity_id),
        )

        async def related(db, cls, reference):
            rows = await db.scalars(select(cls).where(reference == set_id).order_by(cls.id))
            return {row.id: row_to_snapshot_dict(row) for row in rows}

        with _endpoint_db(factory):
            for source_id, target_id in ((previous_id, set_id), (set_id, successor_id)):
                await named_sets.deprecate_named_set(
                    project_id, model_id, source_id, DeprecateRequest(replacement_id=target_id), _USER,
                )
            async with factory() as db:
                expected = {cls: await related(db, cls, reference) for cls, reference in families}
            deleted = await named_sets.delete_named_set(project_id, model_id, set_id, _USER, recoverable=True)
            recovery = NamedSetRecovery.model_validate_json(deleted.body)
            async with factory() as db:
                assert await db.get(NamedSet, set_id) is None
                assert (await db.get(NamedSet, previous_id)).replacement_id is None
                for cls, reference in families:
                    assert not await related(db, cls, reference)

            restored = await named_sets.restore_deleted_named_set(project_id, model_id, recovery, _USER)
            async with factory() as db:
                for cls, reference in families:
                    actual = await related(db, cls, reference)
                    assert expected[cls].keys() <= actual.keys(), cls.__name__
                    assert {ident: actual[ident] for ident in expected[cls]} == expected[cls]
                    if cls is NamedSetVersion:
                        assert len(actual) == len(expected[cls]) + 1
                    else:
                        assert actual == expected[cls]
                assert (await db.get(NamedSet, previous_id)).replacement_id == set_id
            assert (restored.id, restored.replacement_id, restored.certification_status) == (
                set_id, successor_id, "deprecated",
            )

            redone = await named_sets.delete_named_set(project_id, model_id, set_id, _USER, recoverable=True)
            expired = NamedSetRecovery.model_validate_json(redone.body)
            async with factory() as db:
                await db.execute(update(NamedSetDeletion).where(
                    NamedSetDeletion.token == expired.recovery_token,
                ).values(expires_at=func.now()))
                await db.commit()
            with pytest.raises(HTTPException) as error:
                await named_sets.restore_deleted_named_set(project_id, model_id, expired, _USER)
            assert error.value.status_code == 404
            async with factory() as db:
                assert await db.get(NamedSet, set_id) is None
                for cls, reference in families:
                    assert not await related(db, cls, reference)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
@pytest.mark.parametrize("second_action", ["undo-source-first", "undo-target-first", "clear", "replace", "revert-source-and-clear"])
async def test_undo_replacement_respects_other_changes(tenant_schema_pool, second_action):
    """Bug-15386, Bug-15967 and Bug-16790: Recover links in either Undo order and honour later edits."""
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, NamedSet
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.pydantic_models import DeprecateRequest, NamedSetRecovery
    from src.api import named_sets
    from src.api.versions import _restore_version_definition

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, target_id = await _seed_set(factory, "Target")
        source_id, alternative_id = uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            db.add_all([
                NamedSet(id=ident, model_id=model_id, name=name, expression="{}")
                for ident, name in ((source_id, "Source"), (alternative_id, "Alternative"))
            ])
            await db.commit()

        with _endpoint_db(factory):
            async def deprecate(replacement_id):
                await named_sets.deprecate_named_set(
                    project_id, model_id, source_id, DeprecateRequest(replacement_id=replacement_id), _USER,
                )

            async def remove(ident):
                response = await named_sets.delete_named_set(project_id, model_id, ident, _USER, recoverable=True)
                return NamedSetRecovery.model_validate_json(response.body)

            await deprecate(target_id)
            target_token = await remove(target_id)
            if second_action in {"undo-source-first", "undo-target-first"}:
                source_token = await remove(source_id)
                tokens = (source_token, target_token) if second_action == "undo-source-first" else (target_token, source_token)
                expected_id = target_id
            else:
                expected_id = alternative_id if second_action == "replace" else None
                if second_action == "revert-source-and-clear":
                    async with factory() as db:
                        await acquire_model_definition_lock(db, model_id)
                        model = await db.get(Model, model_id)
                        without_target = await snapshot_model(model_id, db)
                        without_source = {
                            **without_target,
                            "named_sets": [
                                row for row in without_target["named_sets"] if row["id"] != str(source_id)
                            ],
                        }
                        await _restore_version_definition(
                            model, without_source, db, tenant_id=_USER.tenant_id, publish=False, actor=_USER.email,
                        )
                        await db.commit()
                        assert await db.get(NamedSet, source_id) is None
                        await acquire_model_definition_lock(db, model_id)
                        await _restore_version_definition(
                            model, without_target, db, tenant_id=_USER.tenant_id, publish=False, actor=_USER.email,
                        )
                        await db.commit()
                await deprecate(expected_id)
                tokens = (target_token,)
            for token in tokens:
                await named_sets.restore_deleted_named_set(project_id, model_id, token, _USER)
            async with factory() as db:
                assert (await db.get(NamedSet, source_id)).replacement_id == expected_id


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_undo_preserves_favourites_and_only_the_most_recent_lists(tenant_schema_pool):
    """Bug-15386 and Bug-16791: A full recency list evicts older uses while retaining favourites."""
    from shared.db.models import NamedSet
    from shared.schemas.pydantic_models import NamedSetRecovery, UserPreferenceToggle
    from src.api import named_sets, preferences

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, set_id = await _seed_set(factory, "Customers")
        recent_ids = [uuid.uuid4() for _ in range(preferences.RECENTLY_USED_CAP)]
        async with factory() as db:
            db.add_all([
                NamedSet(id=ident, model_id=model_id, name=f"List {index}", expression="{}")
                for index, ident in enumerate(recent_ids)
            ])
            await db.commit()

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        with _endpoint_db(factory), patch.object(preferences, "get_tenant_db", tenant_db):
            original = UserPreferenceToggle(entity_type="named_set", entity_id=set_id, favourited=True)
            await preferences.toggle_favourite(project_id, model_id, original, _USER)
            await preferences.record_recently_used(project_id, model_id, original, _USER)
            deleted = await named_sets.delete_named_set(project_id, model_id, set_id, _USER, recoverable=True)
            for ident in recent_ids:
                await preferences.record_recently_used(
                    project_id, model_id, UserPreferenceToggle(entity_type="named_set", entity_id=ident), _USER,
                )
            await named_sets.restore_deleted_named_set(
                project_id, model_id, NamedSetRecovery.model_validate_json(deleted.body), _USER,
            )
            result = await preferences.get_preferences(project_id, model_id, _USER)
            assert result.favourites["named_set"] == [set_id]
            assert result.recently_used["named_set"] == list(reversed(recent_ids))


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_recoverable_delete_captures_a_preference_write_already_in_progress(tenant_schema_pool):
    """Bug-15386: Undo recovers a concurrent favourite committed before deletion."""
    from shared.db.models import UserEntityPreference
    from shared.schemas.pydantic_models import NamedSetRecovery, UserPreferenceToggle
    from src.api import named_sets, preferences

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, set_id = await _seed_set(factory, "Customers")
        validated = asyncio.Event()
        resume_preference = asyncio.Event()
        delete_pid = asyncio.Future()
        user = MagicMock(tenant_id=_USER.tenant_id, user_id="viewer", email="viewer@example.test")
        lock_user_preferences = preferences._lock_user_preferences

        async def pause_after_validation(db, user_id, model_id):
            validated.set()
            await resume_preference.wait()
            await lock_user_preferences(db, user_id, model_id)

        async def tenant_db(_tenant_id):
            async with factory() as db:
                yield db

        async def delete_db(_tenant_id):
            async with factory() as db:
                if not delete_pid.done():
                    delete_pid.set_result(await db.scalar(select(func.pg_backend_pid())))
                yield db

        with (
            patch.object(preferences, "get_tenant_db", tenant_db),
            patch.object(preferences, "_lock_user_preferences", pause_after_validation),
            patch.object(named_sets, "get_tenant_db", delete_db),
        ):
            async with asyncio.TaskGroup() as operations:
                preference = operations.create_task(preferences.toggle_favourite(
                    project_id, model_id,
                    UserPreferenceToggle(entity_type="named_set", entity_id=set_id, favourited=True),
                    user,
                ))
                try:
                    await asyncio.wait_for(validated.wait(), 5)
                    deletion = operations.create_task(named_sets.delete_named_set(
                        project_id, model_id, set_id, _USER, recoverable=True,
                    ))

                    async def delete_waits_for_preference():
                        pid = await delete_pid
                        async with factory() as observer:
                            while not deletion.done():
                                if await observer.scalar(select(func.cardinality(func.pg_blocking_pids(pid)))):
                                    return True
                            return False

                    assert await asyncio.wait_for(delete_waits_for_preference(), 5)
                finally:
                    resume_preference.set()
            assert preference.result() == {"favourited": True}
            recovery = NamedSetRecovery.model_validate_json(deletion.result().body)
            await named_sets.restore_deleted_named_set(project_id, model_id, recovery, _USER)

        async with factory() as db:
            pref = await db.scalar(select(UserEntityPreference).where(UserEntityPreference.entity_id == set_id))
            assert (pref.user_id, pref.preference_type) == (user.user_id, "favourite")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
@pytest.mark.parametrize("withdrawal_path", [
    "deprecate_permanent_delete",
    "deprecate_recoverable_expired_delete",
    "withdraw_to_draft_delete",
    "deprecate_drop_via_earlier_revert",
    "undeployed_deprecate_delete_discard_draft",
])
async def test_whole_model_revert_preserves_withdrawn_certification_across_deletion(
    tenant_schema_pool, withdrawal_path,
):
    """A revert never restores a certification withdrawn before deletion (Bug-17063)."""
    from sqlalchemy import update

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, ModelVersion, NamedSet, NamedSetDeletion
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schemas.pydantic_models import (
        CertifyRequest, DeprecateRequest, NamedSetRecovery, NamedSetUpdate,
    )
    from src.api import named_sets
    from src.api.versions import _restore_version_definition
    from src.auth.middleware import CurrentUser
    from src.named_set_deploy_resolver import resolve_served_named_sets

    admin = CurrentUser(
        user_id=_USER.user_id, tenant_id=_USER.tenant_id, role="tenant_admin",
        email=_USER.email, raw_token=_USER.raw_token,
    )
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        project_id, model_id, set_id = await _seed_set(factory, "Customers")

        async with factory() as db:
            v0_snapshot = await snapshot_model(model_id, db)
            v0_without_set = {
                **v0_snapshot,
                "named_sets": [row for row in v0_snapshot["named_sets"] if row["id"] != str(set_id)],
            }
            v0 = ModelVersion(
                model_id=model_id, version_number=1, created_by=admin.email, snapshot_json=v0_without_set,
            )
            db.add(v0)
            await db.commit()

        with _endpoint_db(factory):
            await named_sets.certify_named_set(project_id, model_id, set_id, CertifyRequest(), admin)

            async with factory() as db:
                v1_snapshot = await snapshot_model(model_id, db)
                v1 = ModelVersion(
                    model_id=model_id, version_number=2, created_by=admin.email, snapshot_json=v1_snapshot,
                )
                db.add(v1)
                await db.flush()
                if withdrawal_path != "undeployed_deprecate_delete_discard_draft":
                    (await db.get(Model, model_id)).deployed_version_id = v1.id
                await db.commit()
                v1_id = v1.id

            if withdrawal_path == "withdraw_to_draft_delete":
                await named_sets.update_named_set(
                    project_id, model_id, set_id, NamedSetUpdate(certification_status="draft"), admin,
                )
            else:
                await named_sets.deprecate_named_set(
                    project_id, model_id, set_id, DeprecateRequest(), admin,
                )

            if withdrawal_path == "deprecate_drop_via_earlier_revert":
                async with factory() as db:
                    await acquire_model_definition_lock(db, model_id)
                    model = await db.get(Model, model_id)
                    reverted_v0 = await _restore_version_definition(
                        model, deepcopy(v0_without_set), db, tenant_id=admin.tenant_id, publish=True, actor=admin.email,
                    )
                    v2 = ModelVersion(
                        model_id=model_id, version_number=3, created_by=admin.email, snapshot_json=reverted_v0,
                    )
                    db.add(v2)
                    await db.flush()
                    model.deployed_version_id = v2.id
                    await db.commit()
            elif withdrawal_path == "deprecate_recoverable_expired_delete":
                deleted = await named_sets.delete_named_set(
                    project_id, model_id, set_id, admin, recoverable=True,
                )
                recovery = NamedSetRecovery.model_validate_json(deleted.body)
                async with factory() as db:
                    await db.execute(update(NamedSetDeletion).where(
                        NamedSetDeletion.token == recovery.recovery_token,
                    ).values(expires_at=func.now()))
                    await db.commit()
            else:
                await named_sets.delete_named_set(
                    project_id, model_id, set_id, admin, recoverable=False,
                )

            async with factory() as db:
                assert await db.get(NamedSet, set_id) is None

            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                model = await db.get(Model, model_id)
                saved_v1 = await db.get(ModelVersion, v1_id)
                publish = withdrawal_path != "undeployed_deprecate_delete_discard_draft"
                restored_snapshot = await _restore_version_definition(
                    model, deepcopy(saved_v1.snapshot_json), db, tenant_id=admin.tenant_id, publish=publish, actor=admin.email,
                )
                if publish:
                    v_next = ModelVersion(
                        model_id=model_id,
                        version_number=4,
                        created_by=admin.email,
                        snapshot_json=restored_snapshot,
                    )
                    db.add(v_next)
                    await db.flush()
                    model.deployed_version_id = v_next.id
                await db.commit()

            expected_status = "draft" if withdrawal_path == "withdraw_to_draft_delete" else "deprecated"
            async with factory() as db:
                restored = await db.get(NamedSet, set_id)
                assert restored is not None
                assert restored.certification_status == expected_status
                model = await db.get(Model, model_id)
                if not publish:
                    assert model.deployed_version_id is None
                    assert (await resolve_served_named_sets(db, model, [restored]))[0] == []
                    await acquire_model_definition_lock(db, model_id)
                    model.deployed_version_id = v1_id
                    await db.commit()
                resolved, _ = await resolve_served_named_sets(db, model, [restored], allow_draft=True)
                assert len(resolved) == 1
                assert resolved[0].named_set.certification_status == expected_status
                assert resolved[0].eligible is (expected_status != "draft")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
@pytest.mark.parametrize("target", ["deployed", "saved"])
@pytest.mark.usefixtures("deploy_bytecode_cache")
async def test_discard_preserves_deleted_named_set_certification(client, override_auth, monkeypatch, target):
    from fastapi import Response
    from starlette.requests import Request

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import Model, ModelVersion, NamedSet, UserAccessBinding
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.named_set_publication import resolve_served_named_sets
    from shared.schemas.pydantic_models import CertifyRequest, DeprecateRequest, NamedSetUpdate
    from shared.tests.named_set_boundary import named_set_model, router_queries
    from shared.tests.real_pg import registered_tenant_authority
    from src.api import named_sets, versions
    from src.auth import rbac
    from src.auth.middleware import CurrentUser

    admin = CurrentUser(user_id="admin", tenant_id="t", role="tenant_admin", email="admin@example.test", raw_token="a")
    viewer = CurrentUser(user_id="viewer", tenant_id="t", role="viewer", email="viewer@example.test", raw_token="v")
    async with (
        _isolated_schema() as (factory, schema),
        named_set_model(schema=schema) as config,
        registered_tenant_authority(_DB_URL, monkeypatch, tenant_id="named-set-boundary"),
        router_queries(schema, config["model_id"], tenant_id="named-set-boundary") as execute,
    ):
        model_id, project_id = uuid.UUID(config["model_id"]), uuid.UUID(config["project_id"])
        withdrawn, approved, late_certified, late_deprecated, hidden, changed = (
            uuid.uuid4() for _ in range(6)
        )

        async def bind_via_router(*, sql, persona_id, **_scope):
            await execute(sql, persona_id=persona_id, _explain=True)
            return True

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(named_set_visibility, "probe_binds", bind_via_router)
        for owner in (versions, rbac, named_sets):
            monkeypatch.setattr(owner, "get_tenant_db", tenant_db)

        async def catalogue(user):
            rows = await named_sets.list_named_sets(
                project_id, model_id, Response(), Request({"type": "http", "headers": []}),
                persona_id=None, reference_name=None, deployed_only=user is viewer, current_user=user,
            )
            return {row.id: row.certification_status for row in rows}

        async def check_consumption(expected):
            assert await catalogue(viewer) == expected
            async with factory() as db:
                # SQL named-list resolution uses this same publication decision.
                live = await db.scalars(select(NamedSet).where(NamedSet.model_id == model_id))
                served, _ = await resolve_served_named_sets(
                    db, await db.get(Model, model_id), live.all(), allow_draft=False,
                )
                assert {row.named_set.id: row.named_set.certification_status for row in served} == expected
                assert all(row.eligible for row in served)

        async def decisions(version_id):
            async with factory() as db:
                model = await db.get(Model, model_id)
                # Evaluate the selected snapshot with the real serving resolver
                # without changing the deployment in the database.
                db.expunge(model)
                model.deployed_version_id = version_id
                live = await db.scalars(select(NamedSet).where(NamedSet.model_id == model_id))
                served, _ = await resolve_served_named_sets(db, model, live.all(), allow_draft=True)
                return {r.named_set.id: (r.named_set.certification_status, r.eligible) for r in served}

        async def saved_versions(db):
            rows = await db.scalars(select(ModelVersion).where(ModelVersion.model_id == model_id))
            return {row.id: row.snapshot_json for row in rows}

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            db.add(UserAccessBinding(
                user_identity=override_auth.user_id, project_id=project_id, model_id=model_id, role="modeler",
            ))
            for ident, name, status in (
                (withdrawn, "Customers", "certified"), (approved, "ApprovedCustomers", "certified"),
                (late_certified, "LateCertified", "draft"), (late_deprecated, "LateDeprecated", "certified"),
                (hidden, "HiddenDeprecated", "draft"), (changed, "ChangedCustomers", "draft"),
            ):
                db.add(NamedSet(
                    id=ident, model_id=model_id, name=name, expression="", list_type="sql_fixed",
                    certification_status=status, builder_definition={
                        "type": "fixedMembers", "dimension": "customer", "members": ["A"], "data_type": "string",
                    },
                ))
            await db.flush()
            deployed = uuid.uuid4()
            db.add(ModelVersion(
                id=deployed, model_id=model_id, version_number=2,
                snapshot_json=await snapshot_model(model_id, db), created_by=admin.email,
            ))
            await db.flush()
            model = await db.get(Model, model_id)
            model.deployed_version_id, model.deploy_epoch = deployed, 7
            saved = await saved_versions(db)
            await db.commit()

        await check_consumption({withdrawn: "certified", approved: "certified", late_deprecated: "certified"})
        # Governance decisions made after the deployment: a withdrawal, an
        # approval of a deployed draft and a deprecation of a certified list.
        await named_sets.update_named_set(
            project_id, model_id, withdrawn, NamedSetUpdate(certification_status="draft"), admin,
        )
        await named_sets.certify_named_set(project_id, model_id, late_certified, CertifyRequest(), admin)
        await named_sets.deprecate_named_set(project_id, model_id, late_deprecated, DeprecateRequest(), admin)
        await named_sets.deprecate_named_set(project_id, model_id, hidden, DeprecateRequest(), admin)
        await named_sets.certify_named_set(project_id, model_id, changed, CertifyRequest(), admin)
        after_governance = {
            approved: "certified", late_certified: "certified", late_deprecated: "deprecated", changed: "certified",
        }
        await check_consumption(after_governance)
        original = await decisions(deployed)
        assert original[hidden] == ("deprecated", False)
        if target == "deployed":
            newer = uuid.uuid4()
            shape = deepcopy(saved[deployed])
            for item in shape["named_sets"]:
                if item["id"] == str(changed):
                    item["builder_definition"]["members"] = ["B"]
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                db.add(ModelVersion(id=newer, model_id=model_id, version_number=3,
                                    snapshot_json=shape, created_by=admin.email))
                await db.commit()
                saved = await saved_versions(db)
            later = await decisions(newer)
            assert later[late_certified] == later[changed] == ("draft", False)
            assert later[withdrawn] == later[late_deprecated] == ("certified", True)

        for ident in original:
            await named_sets.delete_named_set(project_id, model_id, ident, admin, recoverable=False)
        await check_consumption({})

        if target == "saved":
            async def no_remote_effect(*args, **kwargs):
                pass

            for name in ("_evict_query_router_cache", "emit_webhook", "finish_model_publication", "git_target"):
                monkeypatch.setattr(versions, name, no_remote_effect)
            await versions.undeploy_model(project_id, model_id, admin)

        response = await client.post(
            f"/api/v1/projects/{project_id}/models/{model_id}/discard-draft", json={"to": target},
        )
        assert response.status_code == 200, response.text
        assert await catalogue(override_auth) == {withdrawn: "draft", hidden: "deprecated", **after_governance}
        async with factory() as db:
            model = await db.get(Model, model_id)
            assert (model.deployed_version_id, model.deploy_epoch) == ((deployed, 7) if target == "deployed" else (None, 8))
            assert await saved_versions(db) == saved
        if target == "saved":
            await check_consumption({})
            result = await versions.deploy_model(
                project_id, model_id, versions.DeployBody(version_id=deployed), admin, system_db=None,
            )
            assert result["deployed_version_id"] == str(deployed)
        else:
            assert await decisions(newer) == later
        assert await decisions(deployed) == original
        await check_consumption(after_governance)
        await named_sets.certify_named_set(project_id, model_id, withdrawn, CertifyRequest(), admin)
        await check_consumption({withdrawn: "certified", **after_governance})


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
@pytest.mark.usefixtures("deploy_bytecode_cache")
async def test_named_lists_share_preview_sql_xmla_and_import_contracts(monkeypatch, tmp_path):
    """All21 SQL scenarios share one schema and one interpreter per service.

    Single-slot admission and cleanup cover Bug-19213 and Bug-19266.
    Each scenario keeps fresh committed model/source rows and its original
    known answers, permissions, deployed defaults, cells and slicer assertions.
    """
    from shared.tests.named_set_boundary import router_queries, xmla_queries
    from shared.tests.real_pg import registered_tenant_authority
    from shared.tests.schema_setup import empty_reused_schema

    checks = [
        (_check_named_set_consumer_security, (tmp_path,)),
        (_check_sql_list_preview_refresh_and_live_membership_share_the_returned_members, ()),
        *[(_check_filter_membership_is_complete_on_preview_sql_and_xmla, values)
          for values in [(2, 2), (4, 2), (4, 5)]],
        *[(_check_saved_calculated_lists_use_deployed_measure_semantics, values)
          for values in [('topN', 'dynamic_top_n', 'p50', 10, ['B']), ('topN', 'sql_fixed', 'p50', 10, ['B']), ('filter', 'filtered', 'p50', 10, ['B']), ('filter', 'sql_fixed', 'p90', 90, []), ('topN', 'sql_fixed', 'sum', 90, ['A']), ('topN', 'sql_fixed', 'avg', 90, ['B']), ('filter', 'sql_fixed', 'sum', 90, ['A', 'B']), ('filter', 'sql_fixed', 'avg', 90, ['B']), ('topN', 'sql_fixed', 'count', 0, ['A']), ('topN', 'sql_fixed', 'count_distinct', 0, ['B']), ('topN', 'sql_fixed', 'closing', 40, ['B']), ('filter', 'sql_fixed', 'closing', 40, ['B']), ('topN', 'sql_fixed', 'calculated', 40, ['B']), ('filter', 'sql_fixed', 'calculated', 40, ['B']), ('topN', 'sql_fixed', 'rls', 0, ['A'])]],
        *[(_check_imported_list_saved_queries_retarget_and_keep_report_population, (builder,))
          for builder in ("topN", "sql_query")],
    ]
    async with _isolated_schema() as (factory, schema):
        async with (
            registered_tenant_authority(_DB_URL, monkeypatch, tenant_id="named-set-boundary"),
            router_queries(schema, None, tenant_id="named-set-boundary") as router,
            xmla_queries(router) as xmla,
        ):
            async def bind_via_router(*, sql, model_id, persona_id, **_scope):
                packet = await router(
                    sql, model_id=str(model_id), persona_id=persona_id,
                    _explain=True, expected_error="",
                )
                if "error" not in packet:
                    return True
                assert packet["status"] in {400, 403, 422}, packet
                return False

            monkeypatch.setattr("src.api.named_set_visibility.probe_binds", bind_via_router)

            async def field_surface_via_router(model_id, _caller, **scope):
                packet = await router.field_surface({
                    "_field_surface": True, "model_id": model_id, **scope,
                })
                if "error" in packet:
                    raise HTTPException(status_code=packet["status"] or 500, detail=packet["error"])
                return packet["result"]

            monkeypatch.setattr("src.api.named_sets.bound_field_surface", field_surface_via_router)

            async def bind_reference_batch(http_request):
                packet = await router.explain_batch(json.loads(http_request.content))
                if "result" in packet:
                    return httpx.Response(200, json=packet["result"])
                return httpx.Response(packet["status"] or 500, json={"detail": packet["error"]})

            # Concurrent lookups must not restore each other's HTTP client.
            # The router already serializes exchanges on its single pipe.
            def reference_client(**kwargs):
                return httpx.AsyncClient(transport=httpx.MockTransport(bind_reference_batch), **kwargs)

            monkeypatch.setattr(named_set_visibility, "httpx", SimpleNamespace(AsyncClient=reference_client))

            async def bind_batch_via_router(
                *, model_id, statements, persona_id, fact_group_id=None,
                model_fact_groups=None, model_personas=None,
                expected_deployed_version_id=None, require_verdicts=False,
                withhold_unavailable_statements=False, **_transport,
            ):
                if withhold_unavailable_statements:
                    return await _REAL_PROBE_BINDS_BATCH(
                        model_id=model_id, statements=statements, persona_id=persona_id,
                        fact_group_id=fact_group_id, model_fact_groups=model_fact_groups,
                        model_personas=model_personas, expected_deployed_version_id=expected_deployed_version_id,
                        require_verdicts=require_verdicts, withhold_unavailable_statements=True, **_transport,
                    )
                packet = await router.explain_batch({
                    "model_id": str(model_id), "statements": statements, "persona_id": persona_id,
                    "fact_group_id": fact_group_id, "model_fact_groups": model_fact_groups,
                    "model_personas": model_personas,
                    "expected_deployed_version_id": expected_deployed_version_id,
                    "require_verdicts": require_verdicts,
                })
                assert "error" not in packet, packet
                return packet["result"]["verdicts"]

            monkeypatch.setattr(named_set_visibility, "probe_binds_batch", bind_batch_via_router)
            for index, (check, values) in enumerate(checks):
                # Reset only between scenarios. The schema and router start
                # empty, and their context managers dispose of the last case.
                if index:
                    await router.reset_pools()
                    async with factory() as db:
                        await empty_reused_schema(await db.connection(), schema)
                        await db.commit()
                    router.calls.clear()
                with monkeypatch.context() as case_patch:
                    try:
                        await check(case_patch, *values, factory=factory, schema=schema,
                                    router=router, xmla=xmla)
                    except Exception as exc:
                        exc.add_note(f"Named-list scenario: {check.__name__}, parameters={values!r}")
                        raise
