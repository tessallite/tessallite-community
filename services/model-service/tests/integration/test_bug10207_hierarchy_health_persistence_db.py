"""Bug-10207 (FMS-06): hierarchy health findings are durable and coverage-aware.

Real PostgreSQL. The health GET runs for real (only ``get_tenant_db`` and the
scope/role gates are pointed at the isolated schema); persisted state is read
from a fresh session, the way the alerts endpoint reads it.
"""
from __future__ import annotations

import uuid
import sqlite3
import types
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, text

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]

_TABLES = (
    "hierarchy_definitions",
    "hierarchy_levels",
    "hierarchy_level_attributes",
    "hierarchy_health_issues",
    "joins",
)

_USER = MagicMock(tenant_id="t", email="modeler@x.com")


@pytest.mark.asyncio
async def test_hierarchy_health_checks_one_complete_fact_group(tenant_schema_pool):
    """Bug-11475: the second group is reachable; groups are not pooled."""
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        DataSource, FactGroup, FactGroupTableBinding, HierarchyDefinition,
        HierarchyLevel, Model, ModelColumn, ModelTable, ProjectConnection,
    )
    from src.api.hierarchy_health import _check_hierarchy_health

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            connection = ProjectConnection(
                project_id=project_id, display_name="Fixture",
                connection_type="postgresql", encrypted_credentials=b"unused fixture",
            )
            db.add(connection)
            await db.flush()
            source = DataSource(
                model_id=model_id, project_connection_id=connection.id,
                source_type="postgresql", display_name="Fixture",
            )
            db.add(source)
            await db.flush()
            keys = []
            for name in ("actuals", "targets"):
                table = ModelTable(
                    model_id=model_id, source_id=source.id, table_type="fact",
                    physical_name=name, alias=name, display_name=name,
                )
                group = FactGroup(model_id=model_id, name=name, slug=name)
                db.add_all([table, group])
                await db.flush()
                db.add(FactGroupTableBinding(
                    fact_group_id=group.id, model_table_id=table.id,
                ))
                pair = [ModelColumn(
                    model_table_id=table.id, column_name=unit, data_type="integer",
                ) for unit in ("year", "month")]
                db.add_all(pair)
                await db.flush()
                keys.append(pair)
            date_column = ModelColumn(
                model_table_id=keys[0][0].model_table_id,
                column_name="business_date", data_type="date",
            )
            db.add(date_column)
            hier = HierarchyDefinition(
                model_id=model_id, name="Targets", type="explicit",
            )
            db.add(hier)
            await db.flush()
            levels = [HierarchyLevel(
                hierarchy_id=hier.id, ordinal=i, name=key.column_name,
                key_attribute_id=key.id, key_attribute_source="physical_column",
            ) for i, key in enumerate(keys[1])]
            db.add_all(levels)
            await db.commit()

        async with factory() as db:
            issues = await _check_hierarchy_health(db, hier, levels, project_id=project_id)
            assert not any(i["issue_type"] == "unreachable_level_table" for i in issues)
            # A broken definition cannot become healthy by taking one level
            # from each of two disconnected groups.
            levels[0].key_attribute_id = keys[0][0].id
            issues = await _check_hierarchy_health(db, hier, levels, project_id=project_id)
            assert any(i["issue_type"] == "unreachable_level_table" for i in issues)
            levels[0].key_attribute_id = keys[1][0].id
            hier.dimension_kind, hier.calendar_type = "time", "standard"
            hier.date_config = {
                "source_attribute_id": str(date_column.id),
                "source_attribute_source": "physical_column",
            }
            issues = await _check_hierarchy_health(db, hier, levels, project_id=project_id)
            assert any(i["issue_type"] == "unreachable_level_table" for i in issues)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_field", ["key", "date"])
async def test_draft_mapping_edit_checks_the_persisted_deployed_fields(
    tenant_schema_pool, changed_field,
):
    """Real draft rows and deployed snapshot; immutable published query fixture."""
    from shared.db.models import (
        DataSource, Dimension, Model, ModelColumn, ModelTable, ModelVersion,
        ProjectConnection,
    )
    from src.api import hierarchy_key_encoding_check as kec
    from shared.db.model_lock import acquire_model_definition_lock

    tables = (*_TABLES, "dimensions", "model_versions")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            project_id = model.project_id
            connection_id, source_id, table_id = [uuid.uuid4() for _ in range(3)]
            db.add(ProjectConnection(
                id=connection_id, project_id=model.project_id, display_name="Fixture",
                connection_type="postgresql", encrypted_credentials=b"unused fixture",
            ))
            await db.flush()
            db.add(DataSource(
                id=source_id, model_id=model_id, project_connection_id=connection_id,
                source_type="jdbc", display_name="Fixture",
            ))
            await db.flush()
            db.add(ModelTable(
                id=table_id, model_id=model_id, source_id=source_id, table_type="fact",
                physical_name="facts", alias="facts", display_name="Facts",
            ))
            await db.flush()
            key_id, date_id, other_id = [uuid.uuid4() for _ in range(3)]
            db.add_all([
                ModelColumn(id=key_id, model_table_id=table_id, column_name="key", data_type="INTEGER"),
                ModelColumn(id=date_id, model_table_id=table_id, column_name="day", data_type="DATE"),
                ModelColumn(id=other_id, model_table_id=table_id, column_name="other", data_type="INTEGER"),
            ])
            await db.flush()
            key_dim = Dimension(model_id=model_id, name="period_key", source_column_id=key_id)
            date_dim = Dimension(model_id=model_id, name="txn_date", source_column_id=date_id)
            db.add_all([key_dim, date_dim])
            hier = types.SimpleNamespace(
                id=uuid.uuid4(), model_id=model_id, dimension_kind="time", calendar_type="standard",
                date_config={"source_attribute_id": str(date_id), "source_attribute_source": "physical_column"},
            )
            level = types.SimpleNamespace(
                id=uuid.uuid4(), name="Month", ordinal=1, key_attribute_id=key_id,
                key_attribute_source="physical_column", time_unit="month", key_encoding="year_month_integer",
            )
            version_id = uuid.uuid4()
            db.add(ModelVersion(
                id=version_id, model_id=model_id, version_number=1, created_by="fixture",
                snapshot_json={
                    "dimensions": [
                        {"name": "period_key", "source_column_id": str(key_id)},
                        {"name": "txn_date", "source_column_id": str(date_id)},
                    ],
                    "hierarchies": [{"id": str(hier.id), "date_config": hier.date_config,
                        "levels": [{"id": str(level.id), "key_attribute_id": str(key_id),
                            "key_attribute_source": "physical_column", "time_unit": "month",
                            "key_encoding": "year_month_integer"}]}],
                },
            ))
            await db.flush()
            model.deployed_version_id, model.deploy_epoch = version_id, 1
            # The modeller remaps the published name and gives the declared
            # attribute a new alias, without changing the deployed pointer.
            changed = key_dim if changed_field == "key" else date_dim
            attribute_id = key_id if changed_field == "key" else date_id
            changed.source_column_id = other_id
            db.add(Dimension(model_id=model_id, name="draft_alias", source_column_id=attribute_id))
            await db.commit()

        published = sqlite3.connect(":memory:")
        published.execute("CREATE TABLE modely(period_key INTEGER, txn_date TEXT, draft_alias TEXT)")
        published.execute("INSERT INTO modely VALUES (?, ?, ?)", (
            202610 if changed_field == "key" else 202609,
            "2026-09-01" if changed_field == "key" else "2026-10-01",
            "202609" if changed_field == "key" else "2026-09-01",
        ))

        async def execute_published(_model_id, sql, bearer, **kwargs):
            assert bearer == "fixture-caller"
            assert kwargs["persona_id"] == str(persona)
            cursor = published.execute(sql)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()], (str(version_id), 1, "fixture-receipt")

        persona = uuid.uuid4()
        try:
            with patch("src.api.hierarchies._execute_via_router", execute_published):
                async with factory() as db:
                    result = await kec.check_key_encodings(
                        db, hier, [level], model_slug="modely", bearer="fixture-caller",
                        persona_id=persona, user_id="fixture-user", run=True, project_id=project_id,
                    )
        finally:
            published.close()
        assert result.clean_scopes == set()
        assert [issue["issue_type"] for issue in result.issues] == [kec.MISMATCH]


@contextmanager
def _endpoint(factory, on_execute=None):
    from src.api import hierarchy_health as hh

    async def _tenant_db(_tenant_id):
        async with factory() as db:
            if on_execute is not None:
                real_execute = db.execute

                async def _execute(stmt, *a, **kw):
                    await on_execute(real_execute, stmt)
                    return await real_execute(stmt, *a, **kw)

                db.execute = _execute
            yield db

    with (
        patch.object(hh, "get_tenant_db", _tenant_db),
        patch.object(hh, "enforce_model_scope", lambda *a, **k: None),
        patch.object(hh, "ensure_model_in_project", new=AsyncMock()),
    ):
        yield


async def _get_health(model_id):
    from src.api.hierarchy_health import get_hierarchy_health
    from starlette.requests import Request

    return await get_hierarchy_health(
        Request({"type": "http", "headers": []}), uuid.uuid4(), model_id,
        persona_id=None, probe_members=False, current_user=_USER,
    )


async def _seed_empty_explicit_hierarchy(factory):
    from shared.db.models import HierarchyDefinition

    async with factory() as s:
        model_id = await _seed_model(s)
        hier = HierarchyDefinition(
            id=uuid.uuid4(), model_id=model_id, name="Geo", type="explicit",
        )
        s.add(hier)
        await s.commit()
        return model_id, hier.id


async def _open_issues(factory, model_id):
    from shared.db.models import HierarchyHealthIssue

    async with factory() as s:
        return (await s.execute(
            select(HierarchyHealthIssue.issue_type, HierarchyHealthIssue.detail)
            .where(
                HierarchyHealthIssue.model_id == model_id,
                HierarchyHealthIssue.resolved_at.is_(None),
            )
        )).all()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_detected_issue_is_durable_and_not_duplicated(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, _h = await _seed_empty_explicit_hierarchy(factory)
        with _endpoint(factory):
            first = await _get_health(model_id)
            await _get_health(model_id)

        assert first[0].status == "error"
        assert [r[0] for r in await _open_issues(factory, model_id)] == ["empty_levels"]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_repaired_metadata_issue_resolves_durably(tenant_schema_pool):
    from shared.db.models import HierarchyDefinition

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, hier_id = await _seed_empty_explicit_hierarchy(factory)
        with _endpoint(factory):
            await _get_health(model_id)
            async with factory() as s:  # the modeler repairs the definition
                (await s.get(HierarchyDefinition, hier_id)).type = "segment"
                await s.commit()
            await _get_health(model_id)

        assert await _open_issues(factory, model_id) == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_partial_check_never_resolves_unexamined_member_issue(tenant_schema_pool):
    from src.api.hierarchy_health_issues import sync_hierarchy_health_issues

    orphan = {
        "issue_type": "member_orphan_children", "severity": "error",
        "detail": {"parent_level": "Country", "child_level": "City",
                   "sample_keys": ["Atlantis"], "sampled": 1},
    }
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, hier_id = await _seed_empty_explicit_hierarchy(factory)

        async def _sync(issues, members_probed):
            async with factory() as s:
                await sync_hierarchy_health_issues(
                    s, model_id, hier_id, issues, members_probed=members_probed,
                )
                await s.commit()

        await _sync([orphan], members_probed=True)
        rows = await _open_issues(factory, model_id)
        assert [r[0] for r in rows] == ["member_orphan_children"]
        assert "sample_keys" not in rows[0][1], "source member values not persisted"

        await _sync([], members_probed=False)  # metadata-only / partial probe
        assert [r[0] for r in await _open_issues(factory, model_id)] == [
            "member_orphan_children"
        ]

        await _sync([], members_probed=True)  # a full probe found it repaired
        assert await _open_issues(factory, model_id) == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_persistence_failure_still_returns_health_and_writes_nothing(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, _h = await _seed_empty_explicit_hierarchy(factory)

        async def _fail_issue_read(real_execute, stmt):
            if "hierarchy_health_issues" in str(stmt):
                await real_execute(text("SELECT 1 / 0"))  # real PG error

        with _endpoint(factory, on_execute=_fail_issue_read):
            health = await _get_health(model_id)

        assert health[0].status == "error"
        assert await _open_issues(factory, model_id) == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10219_concurrent_checks_persist_one_occurrence(tenant_schema_pool):
    import asyncio

    from src.api.hierarchy_health_issues import sync_hierarchy_health_issues

    finding = {"issue_type": "empty_levels", "severity": "error", "detail": {}}
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, hier_id = await _seed_empty_explicit_hierarchy(factory)

        async def _check():
            async with factory() as s:
                await sync_hierarchy_health_issues(
                    s, model_id, hier_id, [finding], members_probed=False,
                )
                await asyncio.sleep(0.2)  # hold the transaction open
                await s.commit()

        await asyncio.gather(_check(), _check())
        assert [r[0] for r in await _open_issues(factory, model_id)] == ["empty_levels"]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10219_one_clean_check_resolves_every_duplicate(tenant_schema_pool):
    from shared.db.models import HierarchyHealthIssue
    from src.api.hierarchy_health_issues import sync_hierarchy_health_issues

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        model_id, hier_id = await _seed_empty_explicit_hierarchy(factory)
        async with factory() as s:  # legacy duplicates from an unserialised run
            for _ in range(3):
                s.add(HierarchyHealthIssue(
                    hierarchy_id=hier_id, model_id=model_id,
                    issue_type="empty_levels", severity="error", detail={},
                ))
            await s.commit()

        async def _sync(issues):
            async with factory() as s:
                await sync_hierarchy_health_issues(
                    s, model_id, hier_id, issues, members_probed=False,
                )
                await s.commit()

        await _sync([{"issue_type": "empty_levels", "severity": "error", "detail": {}}])
        assert len(await _open_issues(factory, model_id)) == 1, "extra copies retired"
        await _sync([])  # repaired
        assert await _open_issues(factory, model_id) == []
